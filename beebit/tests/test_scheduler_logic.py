from __future__ import annotations

from concurrent.futures import Future

import pytest

from beebit.agent.settings import AgentSettings
from beebit.dispatcher.models import DecideCheckpoint, RunningTask
from beebit.dispatcher.protocol.client import ApiResult
from beebit.dispatcher.runtime.cancellation import TaskCancellation
from beebit.dispatcher.runtime.step_recovery import StepRecoveryStore
from beebit.dispatcher.runtime.workspace import WorkspaceManager
from beebit.dispatcher.scheduler.loop import DispatcherLoop
from beebit.dispatcher.scheduler.worker_select import choose_worker
from beebit.server.models import Fact, ProjectDecide, ProjectSummary

from conftest import FakeClient, make_config, make_goal, make_project, make_step


def _loop(tmp_path, project=None) -> DispatcherLoop:
    loop = DispatcherLoop.__new__(DispatcherLoop)
    loop.config = make_config()
    loop.client = FakeClient(project or make_project())
    loop.workspace = WorkspaceManager(tmp_path / "workspaces")
    loop.recovery = StepRecoveryStore(tmp_path / "recovery")
    loop.agent_settings = AgentSettings(api_key="dummy", model="m", base_url="http://dummy")
    loop._agent_settings_signature = None
    loop.executor = None
    loop.cleanup_executor = None
    loop.futures = {}
    loop.cleanup_futures = {}
    loop.decide_checkpoints = {}
    loop.runtime_project_ids = set()
    loop.worker_unhealthy_until = {}
    loop.worker_rejected_until = {}
    loop.worker_failed_until = {}
    loop.worker_failure_counts = {}
    loop._log_state = {}
    loop._cleanup_pending = set()
    loop._inactive_cleanup_done = {}
    loop.project_cursor = 0
    loop._startup_healthchecks_checked = False
    return loop


def _native_config():
    config = make_config()
    return config.model_copy(
        update={"workers": [config.workers[0].model_copy(update={"type": "native"})]}
    )


def _summary(project_id: str, status: str, *, open_steps: int = 0) -> ProjectSummary:
    return ProjectSummary(
        id=project_id,
        title=project_id,
        status=status,
        created_at="2026-01-01T00:00:00Z",
        fact_count=2,
        goal_count=1,
        active_goal_count=1,
        step_count=open_steps,
        open_step_count=open_steps,
        working_step_count=0,
        unclaimed_step_count=open_steps,
        finding_count=0,
        hint_count=0,
    )


def test_decide_trigger_detects_graph_changes_and_returns_none_when_unchanged(tmp_path) -> None:
    loop = _loop(tmp_path)
    project = make_project(steps=[make_step()])
    loop.decide_checkpoints["proj_001"] = DecideCheckpoint(
        fact_count=2,
        hint_count=1,
        goal_count=1,
        open_step_count=1,
        graph_signature=loop._graph_signature(project),
    )
    assert loop._decide_trigger(project) is None
    assert _loop(tmp_path)._decide_trigger(make_project()) == "initial"

    new_fact = project.model_copy(deep=True)
    new_fact.facts.append(Fact(id="f002", description="new"))
    trigger = loop._decide_trigger(new_fact)
    assert "facts:2->3" in trigger and "graph_state" in trigger

    reprioritised = project.model_copy(deep=True)
    reprioritised.steps[0].priority = 3
    assert loop._decide_trigger(reprioritised) == "graph_state"

    no_open_steps = project.model_copy(deep=True)
    no_open_steps.steps = []
    assert "open_steps:1->0" in loop._decide_trigger(no_open_steps)

    new_goal = project.model_copy(deep=True)
    new_goal.goals.append(make_goal("g002", parent_goal_id="g001", description="sub"))
    assert "goals:1->2" in loop._decide_trigger(new_goal)

    new_hint = project.model_copy(deep=True)
    new_hint.hints[0].content = "changed operator guidance"
    assert loop._decide_trigger(new_hint) == "graph_state"

    # Worker claims and heartbeats are ephemeral and never trigger Decide.
    claimed = project.model_copy(deep=True)
    claimed.steps[0].worker = "w"
    claimed.steps[0].last_heartbeat_at = "2026-01-01T00:00:03Z"
    assert loop._decide_trigger(claimed) is None


def test_initial_project_dispatches_decide(tmp_path) -> None:
    project = make_project(facts=[Fact(id="origin", description="start")], goals=[make_goal()], steps=[])
    loop = _loop(tmp_path, project)
    dispatched: list[tuple[str, str]] = []
    loop._dispatch_decide = lambda _project, trigger: dispatched.append(("decide", trigger)) or True
    loop._dispatch_execute = lambda _project, step: dispatched.append(("execute", step.id)) or True

    assert loop._try_dispatch_project(_summary("proj_001", "active"))
    assert dispatched == [("decide", "initial")]


def test_decide_runs_before_execute_when_graph_changed(tmp_path) -> None:
    project = make_project(steps=[make_step()])
    loop = _loop(tmp_path, project)
    loop.decide_checkpoints["proj_001"] = DecideCheckpoint(
        fact_count=2, hint_count=1, goal_count=1, open_step_count=1,
        graph_signature=loop._graph_signature(project),
    )
    project.facts.append(Fact(id="f002", description="new"))
    dispatched: list[tuple[str, str]] = []
    loop._dispatch_decide = lambda _project, trigger: dispatched.append(("decide", trigger)) or True
    loop._dispatch_execute = lambda _project, step: dispatched.append(("execute", step.id)) or True

    assert loop._try_dispatch_project(_summary("proj_001", "active"))
    assert dispatched == [("decide", "facts:2->3,graph_state")]


def test_decide_lease_is_a_barrier_for_new_execute_claims(tmp_path) -> None:
    project = make_project(steps=[make_step()])
    project.project.decide = ProjectDecide(
        worker="decider", trigger="graph_state",
        started_at="2026-01-01T00:00:05Z", last_heartbeat_at="2026-01-01T00:00:05Z",
    )
    loop = _loop(tmp_path, project)
    loop.runtime_project_ids = {"proj_001"}
    dispatched: list[tuple[str, str]] = []
    loop._dispatch_decide = lambda _project, trigger: dispatched.append(("decide", trigger)) or True
    loop._dispatch_execute = lambda _project, step: dispatched.append(("execute", step.id)) or True

    assert not loop._try_dispatch_project(_summary("proj_001", "active"))
    assert dispatched == []


def test_unclaimed_steps_are_dispatched_by_priority_then_age(tmp_path) -> None:
    steps = [
        make_step("s001", priority=0, created_at="2026-01-01T00:00:01Z"),
        make_step("s002", priority=5, created_at="2026-01-01T00:00:02Z"),
        make_step("s003", priority=5, created_at="2026-01-01T00:00:03Z"),
        make_step("s004", description="abandoned", abandoned=True),
        make_step("s005", description="claimed", worker="other"),
    ]
    project = make_project(steps=steps)
    loop = _loop(tmp_path, project)
    loop.decide_checkpoints["proj_001"] = DecideCheckpoint(
        fact_count=2, hint_count=1, goal_count=1, open_step_count=3,
        graph_signature=loop._graph_signature(project),
    )
    loop._dispatch_decide = lambda *_args: pytest.fail("decide must not run")
    order: list[str] = []
    loop._dispatch_execute = lambda _project, step: order.append(step.id) or True

    assert loop._try_dispatch_project(_summary("proj_001", "active"))
    assert order == ["s002"]


def test_a_step_that_needs_attention_is_not_retried_but_other_steps_can_run(tmp_path) -> None:
    project = make_project(steps=[make_step("s001", priority=9), make_step("s002", priority=1)])
    loop = _loop(tmp_path, project)
    loop.decide_checkpoints["proj_001"] = DecideCheckpoint(
        fact_count=2, hint_count=1, goal_count=1, open_step_count=2,
        graph_signature=loop._graph_signature(project),
    )
    loop.recovery.save({
        "project_id": "proj_001", "step_id": "s001", "status": "needs_attention",
        "instance": [project.project.created_at, "2026-01-01T00:00:02Z"],
        "worker_identity": "whatever", "summary_attempts": 0, "commit_attempts": 0,
        "retry_after": 0,
    })
    order: list[str] = []
    loop._dispatch_execute = lambda _project, step: order.append(step.id) or True

    assert loop._try_dispatch_project(_summary("proj_001", "active"))
    assert order == ["s002"]


def test_refresh_runtime_projects_discards_inactive_checkpoints_and_cleanup_markers(tmp_path) -> None:
    loop = _loop(tmp_path)
    loop.runtime_project_ids = {"active", "stopped", "deleted"}
    loop.decide_checkpoints = {"active": DecideCheckpoint(1, 0, 1, 0), "stopped": DecideCheckpoint(1, 0, 1, 0)}
    loop._inactive_cleanup_done = {
        "active": "stopped",
        "stopped": "stopped",
        "changed": "completed",
        "deleted": "completed",
    }

    loop._refresh_runtime_projects(
        [
            _summary("active", "active"),
            _summary("stopped", "stopped"),
            _summary("changed", "stopped"),
        ]
    )

    assert loop.runtime_project_ids == {"active"}
    assert loop._inactive_cleanup_done == {"stopped": "stopped"}
    assert list(loop.decide_checkpoints) == ["active"]


def test_reap_cleanup_future_records_only_successful_inactive_cleanup(tmp_path) -> None:
    loop = _loop(tmp_path)
    succeeded: Future[bool] = Future()
    failed: Future[bool] = Future()
    succeeded.set_result(True)
    failed.set_result(False)
    loop.cleanup_futures = {
        succeeded: ("ws-success", "proj-success", "completed"),
        failed: ("ws-failed", "proj-failed", "stopped"),
    }
    loop._cleanup_pending = {"ws-success", "ws-failed"}
    loop._inactive_cleanup_done = {"proj-failed": "stopped"}

    loop._reap_cleanup_futures()

    assert loop.cleanup_futures == {}
    assert loop._cleanup_pending == set()
    assert loop._inactive_cleanup_done == {"proj-success": "completed"}


def test_choose_worker_prefers_priority_then_lower_running_count() -> None:
    workers = make_config().workers
    first = workers[0].model_copy(update={"name": "first", "priority": 0})
    busy = workers[0].model_copy(update={"name": "busy", "priority": 0})
    lower_priority = workers[0].model_copy(update={"name": "lower", "priority": 1})

    ordered = choose_worker([lower_priority, busy, first], {"busy": 2, "first": 0, "lower": 0})

    assert [worker.name for worker in ordered] == ["first", "busy", "lower"]


def test_cancel_inactive_tasks_marks_stopped_and_deleted_projects(tmp_path) -> None:
    loop = _loop(tmp_path)
    stopped = TaskCancellation()
    deleted = TaskCancellation()
    loop.futures = {
        Future(): RunningTask("stopped", "execute", "worker", stopped, step_id="s001"),
        Future(): RunningTask("deleted", "decide", "worker", deleted),
    }

    loop._cancel_inactive_tasks([_summary("stopped", "stopped")])

    assert stopped.reason == "stopped"
    assert deleted.reason == "deleted"


def test_initialize_decide_checkpoints_only_for_active_projects_with_open_steps(tmp_path) -> None:
    loop = _loop(tmp_path)
    active = _summary("active", "active", open_steps=1)
    loop._initialize_decide_checkpoints(
        [active, _summary("idle", "active"), _summary("stopped", "stopped", open_steps=2)]
    )

    assert loop.decide_checkpoints == {
        "active": DecideCheckpoint(fact_count=2, hint_count=0, goal_count=1, open_step_count=1)
    }


def test_select_worker_reports_busy_unhealthy_rejected_failed_and_unsupported(tmp_path, monkeypatch) -> None:
    loop = _loop(tmp_path)
    base = make_config()
    busy = base.workers[0].model_copy(update={"name": "busy", "task_types": ["decide"]})
    unhealthy = base.workers[0].model_copy(update={"name": "unhealthy", "task_types": ["decide"]})
    rejected = base.workers[0].model_copy(update={"name": "rejected", "task_types": ["decide"]})
    failed = base.workers[0].model_copy(update={"name": "failed", "task_types": ["decide"]})
    unsupported = base.workers[0].model_copy(update={"name": "unsupported", "task_types": ["execute"]})
    loop.config = base.model_copy(update={"workers": [busy, unhealthy, rejected, failed, unsupported]})
    loop.futures = {Future(): RunningTask("proj", "decide", "busy", TaskCancellation())}
    loop.worker_unhealthy_until = {"unhealthy": 110.0}
    loop.worker_rejected_until = {("proj", "decide", "rejected"): 120.0}
    loop.worker_failed_until = {("proj", "decide", "failed"): 130.0}
    monkeypatch.setattr("beebit.dispatcher.scheduler.loop.time.time", lambda: 100.0)

    selection = loop._select_worker("proj", "decide")

    assert selection.worker is None
    assert selection.blocked_busy == ["busy(1/1)"]
    assert selection.blocked_unhealthy == ["unhealthy(10.0s)"]
    assert selection.blocked_rejected == ["rejected(20.0s)"]
    assert selection.blocked_failed == ["failed(30.0s)"]
    assert selection.blocked_task_type == ["unsupported"]


def test_startup_healthcheck_skips_when_model_not_configured(tmp_path) -> None:
    loop = _loop(tmp_path)
    loop.config = _native_config()
    loop.client = type("Client", (), {"get_agent_settings": lambda _self: AgentSettings(api_key="", model="", base_url="")})()
    loop._startup_healthchecks_checked = False

    loop.run_startup_healthchecks()

    assert loop._startup_healthchecks_checked
    assert loop.agent_settings is None


def test_startup_healthcheck_force_raises_when_model_not_configured(tmp_path) -> None:
    loop = _loop(tmp_path)
    loop.config = _native_config()
    loop.client = type("Client", (), {"get_agent_settings": lambda _self: AgentSettings(api_key="", model="", base_url="")})()
    loop._startup_healthchecks_checked = False

    with pytest.raises(RuntimeError, match="not configured"):
        loop.run_startup_healthchecks(force=True)


def test_startup_healthcheck_pings_configured_model(tmp_path) -> None:
    loop = _loop(tmp_path)
    loop.config = _native_config()
    settings = AgentSettings(api_key="dummy", model="deepseek-chat", base_url="http://model")
    loop.client = type(
        "Client",
        (),
        {
            "get_agent_settings": lambda _self: settings,
            "test_agent_settings": lambda _self: ApiResult(200, {"ok": True}),
        },
    )()
    loop._startup_healthchecks_checked = False

    loop.run_startup_healthchecks(force=True)

    assert loop.agent_settings is settings
    assert loop._startup_healthchecks_checked


def test_mock_only_startup_skips_model_healthcheck(tmp_path) -> None:
    loop = _loop(tmp_path)
    loop.agent_settings = None
    loop._startup_healthchecks_checked = False

    loop.run_startup_healthchecks(force=True)

    assert loop._startup_healthchecks_checked
    assert loop.agent_settings is None
