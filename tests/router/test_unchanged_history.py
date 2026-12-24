"""Skipping repeated work must never skip a change."""

import json
import sqlite3
import time
from pathlib import Path

import pytest
from tests.router.support import command_graph_json, create_instance, start_run

from millrace.router import control
from millrace.router import store_validation as validation
from millrace.router.records import CommandResult, RouterError
from millrace.router.store import Store, new_id

GOOD = CommandResult(b'{"outcome":"READY"}', b"", "completed", "stopped", exit_code=0)


def _counted(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    calls: list[float] = []
    original = Store.validate

    def validate(store: Store) -> None:
        calls.append(time.monotonic())
        original(store)

    monkeypatch.setattr(Store, "validate", validate)
    return calls


def test_waiting_engine_replays_history_only_after_a_commit(
    single_flow: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow, project, home = single_flow
    instance = str(create_instance(workflow, project, state_home=home)["instance_id"])
    calls, during = _counted(monkeypatch), []

    def invocation(*args: object) -> CommandResult:
        time.sleep(0.2)  # let the reservation settle
        started = time.monotonic()
        time.sleep(0.6)
        during.extend(item for item in list(calls) if item > started)
        return GOOD

    monkeypatch.setattr("millrace.router.engine.invoke", invocation)
    assert start_run(instance, state_home=home)["status"] == "succeeded"
    assert len(during) <= 1


def test_waiting_engine_refuses_history_changed_by_another_connection(
    single_flow: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow, project, home = single_flow
    instance = str(create_instance(workflow, project, state_home=home)["instance_id"])
    store_path = control.load_instance(instance, home).store_path
    calls, after = _counted(monkeypatch), []

    def invocation(*args: object) -> CommandResult:
        time.sleep(0.2)
        with sqlite3.connect(store_path) as connection:
            connection.execute("UPDATE states SET reason='forged' WHERE version=1")
        connection.close()
        changed, deadline = time.monotonic(), time.monotonic() + 3
        while time.monotonic() < deadline and not after:
            after.extend(item for item in list(calls) if item > changed)
            time.sleep(0.01)
        return GOOD

    monkeypatch.setattr("millrace.router.engine.invoke", invocation)
    with pytest.raises(RouterError, match="run_integrity"):
        control.start_run(
            instance,
            state_home=home,
            request_id=new_id(),
            expected_state_version=1,
        )
    assert after, "the engine noticed the commit while its worker was still running"
    connection = sqlite3.connect(store_path)
    assert connection.execute("SELECT count(*) FROM transitions").fetchone()[0] == 0
    connection.close()


def test_live_draft_reuse_ends_with_any_changed_control(
    single_flow: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow, project, home = single_flow
    data = json.loads(workflow.read_text())
    data["control_files"] = ["helper.txt"]
    helper = workflow.parent / "helper.txt"
    script = workflow.parent / "scripts/draft.py"
    helper.write_text("old")
    workflow.write_text(command_graph_json(data))
    instance = str(create_instance(workflow, project, state_home=home)["instance_id"])
    run = str(start_run(instance, state_home=home)["id"])
    store = Store(control.load_instance(instance, home), readonly=True)
    try:
        first = store.draft(run)
        assert store.draft(run) is first
        for path in (helper, script, workflow):
            original = path.read_bytes()
            path.write_bytes(original + b"\n")
            changed = store.draft(run)
            assert changed is not first
            assert changed.candidate_id != first.candidate_id
            path.unlink()
            missing = store.draft(run)
            assert missing.revision is None and missing.diagnostic is not None
            path.write_bytes(original)
            assert store.draft(run) == first
            first = store.draft(run)
    finally:
        store.close()


def test_writers_matches_each_single_writer(
    single_flow: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow, project, home = single_flow
    instance = str(create_instance(workflow, project, state_home=home)["instance_id"])
    monkeypatch.setattr(
        "millrace.router.engine.invoke",
        lambda *args: CommandResult(b"", b"", "failed", "unknown", "lost"),
    )
    run = str(start_run(instance, state_home=home)["id"])
    store = Store(control.load_instance(instance, home), readonly=True)
    try:
        writers = store.writers(run)
        assert writers == {item: store.writer(item) for item in writers}
        assert set(writers.values()) == {"unknown"}
        assert not store.quiescent(run)
    finally:
        store.close()


def test_replay_validates_adapters_once_per_revision(
    single_flow: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow, project, home = single_flow
    data = json.loads(workflow.read_text())
    nodes = data["planes"]["main"]["nodes"]
    nodes["draft"]["on"] = {"READY": {"goto": "draft"}}
    data["limits"]["max_invocations"] = 5
    workflow.write_text(command_graph_json(data))
    instance = str(create_instance(workflow, project, state_home=home)["instance_id"])
    result = start_run(instance, state_home=home)
    assert result["count"] == 5
    seen: list[str] = []
    original = validation.validate_adapters
    monkeypatch.setattr(
        validation,
        "validate_adapters",
        lambda revision, *args: (
            seen.append(revision.revision_id),
            original(revision, *args),
        ),
    )
    Store(control.load_instance(instance, home), readonly=True).close()
    assert len(seen) == len(set(seen)) == 1
