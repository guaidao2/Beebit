from __future__ import annotations

import json
import time

import pytest

from beebit.agent.settings import AgentSettings
from beebit.dispatcher.protocol.client import ApiResult
from beebit.dispatcher.runtime.cancellation import TaskCancellation
from beebit.dispatcher.runtime.step_recovery import StepRecoveryStore, worker_identity
from beebit.dispatcher.runtime.workspace import WorkspaceManager
from beebit.dispatcher.tasks.decide import decide_tool_outcome, validate_mutations_against_graph
from beebit.dispatcher.tasks.execute import run_execute_task

from conftest import FakeClient, make_config, make_goal, make_project, make_step


def _record(project, step, worker, settings, **overrides) -> dict:
    data = {
        "project_id": project.project.id,
        "step_id": step.id,
        "status": "commit_pending",
        "instance": [project.project.created_at, step.created_at],
        "worker": worker.name,
        "worker_identity": worker_identity(worker, settings),
        "session": None,
        "payload": {"description": "already validated fact"},
        "summary_attempts": 0,
        "commit_attempts": 0,
        "created_at": time.time(),
        "retry_after": 0,
        "last_outcome": "running",
    }
    data.update(overrides)
    return data


def _setup(tmp_path):
    config = make_config()
    worker = config.workers[0]
    settings = AgentSettings(api_key="x", model="m", base_url="http://x")
    project = make_project(steps=[make_step()])
    store = StepRecoveryStore(tmp_path / "recovery")
    workspace = WorkspaceManager(tmp_path / "ws")
    return config, worker, settings, project, project.steps[0], store, workspace


def test_recovery_store_roundtrip_ready_and_instance_guard(tmp_path) -> None:
    store = StepRecoveryStore(tmp_path / "recovery")
    project = make_project(steps=[make_step()])
    step = project.steps[0]
    record = {
        "project_id": "proj_001", "step_id": "s001", "status": "summary_pending",
        "instance": [project.project.created_at, step.created_at],
        "session": "some-session.json", "payload": None,
        "summary_attempts": 1, "commit_attempts": 0, "retry_after": 0,
    }
    store.save(record)
    loaded = store.load("proj_001", "s001")
    assert loaded["status"] == "summary_pending" and loaded["summary_attempts"] == 1
    assert StepRecoveryStore.ready(loaded)
    assert not StepRecoveryStore.ready({**loaded, "retry_after": time.time() + 1000})
    assert not StepRecoveryStore.ready({**loaded, "session": None})
    assert not StepRecoveryStore.ready({**loaded, "status": "needs_attention"})
    assert not StepRecoveryStore.ready({**loaded, "status": "running"})
    assert StepRecoveryStore.ready(None)
    assert StepRecoveryStore.ready({**loaded, "status": "commit_pending", "session": None, "payload": {"description": "x"}})

    assert store.for_step(project, step)["status"] == "summary_pending"

    # A stale record from a deleted/recreated project with reused IDs is archived, never replayed.
    store.save({**record, "instance": ["old-project-created-at", "old-step-created-at"]})
    assert store.for_step(project, step) is None
    assert list((tmp_path / "recovery").glob("archived-*.json"))
    assert not (tmp_path / "recovery").glob("*.json") or all(
        p.name.startswith("archived-") for p in (tmp_path / "recovery").glob("*.json")
    )


def test_recovery_store_reads_corrupt_or_invalid_records_as_needs_attention(tmp_path) -> None:
    store = StepRecoveryStore(tmp_path / "recovery")
    path = store._path("proj_001", "s001")
    path.write_text("{not json", encoding="utf-8")
    assert store.load("proj_001", "s001")["status"] == "needs_attention"

    store.save({
        "project_id": "proj_001", "step_id": "s001", "status": "summary_pending",
        "summary_attempts": -1, "commit_attempts": 0,
    })
    assert store.load("proj_001", "s001")["status"] == "needs_attention"


def test_recovery_store_turns_stale_running_with_session_into_summary_pending(tmp_path) -> None:
    store = StepRecoveryStore(tmp_path / "recovery")
    store.save({
        "project_id": "proj_001", "step_id": "s001", "status": "running",
        "session": None, "payload": None, "summary_attempts": 0, "commit_attempts": 0,
        "retry_after": 0, "last_outcome": "running",
    })
    session_path = tmp_path / "execute-execute-s001.json"
    session_path.write_text(json.dumps({"messages": [{"role": "user", "content": "hi"}]}), encoding="utf-8")

    changed = store.recover_stale_running(lambda _pid, _sid: session_path)

    assert changed == [("proj_001", "s001", "summary_pending")]
    record = store.load("proj_001", "s001")
    assert record["session"] == str(session_path)
    assert record["interruption_reason"] == "dispatcher_restart"
    assert StepRecoveryStore.ready(record)


def test_recovery_store_fails_closed_when_stale_running_has_no_usable_session(tmp_path) -> None:
    store = StepRecoveryStore(tmp_path / "recovery")
    for step_id in ("s001", "s002", "s003"):
        store.save({
            "project_id": "proj_001", "step_id": step_id, "status": "running",
            "session": None, "payload": None, "summary_attempts": 0, "commit_attempts": 0,
            "retry_after": 0, "last_outcome": "running",
        })
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"messages": []}), encoding="utf-8")
    paths = {"s001": tmp_path / "missing.json", "s002": empty, "s003": tmp_path / "bad.json"}
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")

    changed = store.recover_stale_running(lambda _pid, sid: paths[sid])

    assert sorted(changed) == [
        ("proj_001", "s001", "needs_attention"),
        ("proj_001", "s002", "needs_attention"),
        ("proj_001", "s003", "needs_attention"),
    ]
    record = store.load("proj_001", "s001")
    assert record["status"] == "needs_attention"
    assert record["reason"] == "interrupted_no_session"
    assert record["last_outcome"] == "interrupted_by_restart"


def test_worker_identity_changes_with_model_but_not_with_api_key() -> None:
    config = make_config()
    worker = config.workers[0]
    first = worker_identity(worker, AgentSettings(provider="openai", base_url="http://x", model="a"))
    same = worker_identity(worker, AgentSettings(provider="openai", base_url="http://x", model="a", api_key="different"))
    other_model = worker_identity(worker, AgentSettings(provider="openai", base_url="http://x", model="b"))
    assert first == same
    assert first != other_model


def test_commit_pending_replays_validated_payload_and_marks_done(tmp_path) -> None:
    config, worker, settings, project, step, store, workspace = _setup(tmp_path)
    client = FakeClient(project)
    store.save(_record(project, step, worker, settings))

    outcome = run_execute_task(config, client, workspace, settings, project, step, worker, TaskCancellation(), store)

    assert outcome == "success"
    assert len(client.concluded) == 1
    pid, sid, worker_name, description, findings = client.concluded[0]
    assert (pid, sid, worker_name, description, findings) == (
        "proj_001", "s001", "test-worker", "already validated fact", None,
    )
    assert store.load("proj_001", "s001")["status"] == "done"
    assert client.released  # lease released after the task


def test_commit_pending_replay_with_findings_keeps_findings(tmp_path) -> None:
    config, worker, settings, project, step, store, workspace = _setup(tmp_path)
    client = FakeClient(project)
    finding = {
        "title": "SQLi", "description": "confirmed", "severity": "high",
        "kind": "security_vulnerability", "data": {"endpoint": "/login"},
    }
    other = {
        "title": "Leaked credential", "description": "credential leaked in the same response",
        "severity": "medium", "kind": "credential", "data": {"user": "admin"},
    }
    store.save(_record(
        project, step, worker, settings,
        payload={"description": "fact", "findings": [finding, other]},
    ))

    outcome = run_execute_task(config, client, workspace, settings, project, step, worker, TaskCancellation(), store)

    assert outcome == "success"
    assert client.concluded[0][4] == [finding, other]


def test_commit_already_closed_is_treated_as_success(tmp_path) -> None:
    config, worker, settings, project, step, store, workspace = _setup(tmp_path)
    client = FakeClient(project, concluded_result=ApiResult(409, {"detail": "Step already concluded"}))
    store.save(_record(project, step, worker, settings))

    outcome = run_execute_task(config, client, workspace, settings, project, step, worker, TaskCancellation(), store)

    assert outcome == "success"
    assert store.load("proj_001", "s001")["status"] == "done"


def test_commit_write_failure_stays_commit_pending_with_backoff(tmp_path) -> None:
    config, worker, settings, project, step, store, workspace = _setup(tmp_path)
    client = FakeClient(project, concluded_result=ApiResult(500, text="boom"))
    store.save(_record(project, step, worker, settings))

    outcome = run_execute_task(config, client, workspace, settings, project, step, worker, TaskCancellation(), store)

    assert outcome == "commit_pending"
    record = store.load("proj_001", "s001")
    assert record["status"] == "commit_pending"
    assert record["commit_attempts"] == 1
    assert record["retry_after"] > time.time()
    assert record["payload"] == {"description": "already validated fact"}


def test_needs_attention_is_never_replayed(tmp_path) -> None:
    config, worker, settings, project, step, store, workspace = _setup(tmp_path)
    client = FakeClient(project)
    store.save(_record(project, step, worker, settings, status="needs_attention", payload=None, session=None))

    outcome = run_execute_task(config, client, workspace, settings, project, step, worker, TaskCancellation(), store)

    assert outcome == "needs_attention"
    assert client.concluded == []
    assert store.load("proj_001", "s001")["status"] == "needs_attention"


def test_summary_pending_waits_for_retry_after(tmp_path) -> None:
    config, worker, settings, project, step, store, workspace = _setup(tmp_path)
    client = FakeClient(project)
    store.save(_record(
        project, step, worker, settings, status="summary_pending", payload=None,
        session=str(tmp_path / "session.json"), retry_after=time.time() + 500,
    ))

    outcome = run_execute_task(config, client, workspace, settings, project, step, worker, TaskCancellation(), store)

    assert outcome == "summary_pending"
    assert client.concluded == []


def test_worker_identity_change_marks_record_needs_attention(tmp_path) -> None:
    config, worker, settings, project, step, store, workspace = _setup(tmp_path)
    client = FakeClient(project)
    store.save(_record(project, step, worker, settings, worker_identity="stale-identity"))

    outcome = run_execute_task(config, client, workspace, settings, project, step, worker, TaskCancellation(), store)

    assert outcome == "needs_attention"
    assert client.concluded == []
    record = store.load("proj_001", "s001")
    assert record["status"] == "needs_attention" and record["reason"] == "worker_identity_changed"


def test_decide_mutations_are_validated_against_current_graph() -> None:
    project = make_project(
        steps=[
            make_step("s001", worker="w"),
            make_step("s002", to="f001", concluded_at="2026-01-01T00:01:00Z"),
            make_step("s003", abandoned=True),
            make_step("s004", goal_id="g003"),
        ],
        goals=[
            make_goal("g001"),
            make_goal("g002", parent_goal_id="g001"),
            make_goal("g003", parent_goal_id="g002"),
            make_goal("g004", parent_goal_id="g001", status="completed", completed_at="2026-01-01T00:01:00Z"),
            make_goal("g005", parent_goal_id="g001"),
        ],
    )

    validate_mutations_against_graph(
        {"steps": [{"from": ["origin"], "description": "x", "goal_id": "g001"}]}, project
    )
    with pytest.raises(ValueError, match="unknown facts"):
        validate_mutations_against_graph({"steps": [{"from": ["nope"], "description": "x"}]}, project)
    with pytest.raises(ValueError, match="inactive or unknown goal"):
        validate_mutations_against_graph({"steps": [{"from": ["origin"], "description": "x", "goal_id": "g004"}]}, project)
    with pytest.raises(ValueError, match="claimed step"):
        validate_mutations_against_graph({"step_updates": [{"id": "s001", "priority": 1}]}, project)
    with pytest.raises(ValueError, match="closed step"):
        validate_mutations_against_graph({"step_updates": [{"id": "s002", "priority": 1}]}, project)
    with pytest.raises(ValueError, match="closed step"):
        validate_mutations_against_graph({"step_updates": [{"id": "s003", "action": "abandon"}]}, project)
    with pytest.raises(ValueError, match="unknown step"):
        validate_mutations_against_graph({"step_updates": [{"id": "s999", "priority": 1}]}, project)
    with pytest.raises(ValueError, match="inactive or unknown parent"):
        validate_mutations_against_graph(
            {"sub_goals": [{"action": "create", "description": "x", "parent_goal_id": "g004"}]}, project
        )
    with pytest.raises(ValueError, match="cannot delete goal"):
        validate_mutations_against_graph({"sub_goals": [{"action": "delete", "id": "g001"}]}, project)
    with pytest.raises(ValueError, match="children"):
        validate_mutations_against_graph({"sub_goals": [{"action": "delete", "id": "g002"}]}, project)
    # An active Sub Goal referenced by Steps may be deleted; the server re-attaches its Steps to the parent.
    validate_mutations_against_graph({"sub_goals": [{"action": "delete", "id": "g003"}]}, project)
    validate_mutations_against_graph(
        {"sub_goals": [{"action": "delete", "id": "g005"}, {"action": "create", "description": "y", "parent_goal_id": "g001"}]},
        project,
    )


def test_decide_tool_outcome_maps_tool_runs() -> None:
    assert decide_tool_outcome(None) is None
    assert decide_tool_outcome({"used_tools": False, "mutations": [], "completed_goals": []}) is None
    assert decide_tool_outcome({"used_tools": True, "mutations": [{"tool": "add_step"}], "completed_goals": []}) == "success"
    assert decide_tool_outcome(
        {"used_tools": True, "mutations": [{"tool": "complete_goal"}], "completed_goals": ["g001"]}
    ) == "continue"
