from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from typing import Any

from fastapi.testclient import TestClient
from pydantic import TypeAdapter
import pytest

from beebit.agent.settings import AgentSettings
from beebit.dispatcher.config import DispatchConfig
from beebit.dispatcher.protocol.client import ApiResult
from beebit.dispatcher.runtime.step_recovery import StepRecoveryStore
from beebit.dispatcher.runtime.workspace import WorkspaceManager
from beebit.dispatcher.scheduler.loop import DispatcherLoop
from beebit.server import db
from beebit.server.app import app
from beebit.server.models import ProjectDetail, ProjectSummary, Settings


class InProcessClient:
    def __init__(self, http: TestClient):
        self.http = http
        self._summaries = TypeAdapter(list[ProjectSummary])

    def close(self) -> None:
        return None

    def list_projects(self) -> list[ProjectSummary]:
        response = self.http.get("/projects")
        response.raise_for_status()
        return self._summaries.validate_python(response.json())

    def get_project(self, project_id: str) -> ProjectDetail:
        response = self.http.get(f"/projects/{project_id}")
        response.raise_for_status()
        return ProjectDetail.model_validate(response.json())

    def get_settings(self) -> Settings:
        response = self.http.get("/settings")
        response.raise_for_status()
        return Settings.model_validate(response.json())

    def export_project(self, project_id: str) -> str:
        response = self.http.get(f"/projects/{project_id}/export?format=yaml")
        response.raise_for_status()
        return response.text

    def step_heartbeat(self, project_id: str, step_id: str, worker: str) -> ApiResult:
        return self._post(f"/projects/{project_id}/steps/{step_id}/heartbeat", {"worker": worker})

    def release_step(self, project_id: str, step_id: str, worker: str) -> ApiResult:
        return self._post(f"/projects/{project_id}/steps/{step_id}/release", {"worker": worker})

    def conclude(self, project_id: str, step_id: str, worker: str, description: str, *, finding=None) -> ApiResult:
        body: dict[str, Any] = {"worker": worker, "description": description}
        if finding is not None:
            body["finding"] = finding
        return self._post(f"/projects/{project_id}/steps/{step_id}/conclude", body)

    def create_step(self, project_id: str, from_ids: list[str], description: str, creator: str, *, goal_id=None, priority: int = 0) -> ApiResult:
        body: dict[str, Any] = {"from": from_ids, "description": description, "creator": creator, "priority": priority}
        if goal_id is not None:
            body["goal_id"] = goal_id
        return self._post(f"/projects/{project_id}/steps", body)

    def update_step(self, project_id: str, step_id: str, *, priority=None, goal_id=None, abandoned=None) -> ApiResult:
        body: dict[str, Any] = {}
        if priority is not None:
            body["priority"] = priority
        if goal_id is not None:
            body["goal_id"] = goal_id
        if abandoned is not None:
            body["abandoned"] = abandoned
        return self._request("PATCH", f"/projects/{project_id}/steps/{step_id}", body)

    def create_goal(self, project_id: str, description: str, creator: str, *, parent_goal_id=None, priority: int = 0) -> ApiResult:
        body: dict[str, Any] = {"description": description, "creator": creator, "priority": priority}
        if parent_goal_id is not None:
            body["parent_goal_id"] = parent_goal_id
        return self._post(f"/projects/{project_id}/goals", body)

    def delete_goal(self, project_id: str, goal_id: str) -> ApiResult:
        return self._request("DELETE", f"/projects/{project_id}/goals/{goal_id}", None)

    def complete_goal(self, project_id: str, goal_id: str, fact_ids: list[str], description: str, worker: str) -> ApiResult:
        return self._post(
            f"/projects/{project_id}/goals/{goal_id}/complete",
            {"from": fact_ids, "description": description, "worker": worker},
        )

    def claim_decide(self, project_id: str, worker: str, trigger: str) -> ApiResult:
        return self._post(f"/projects/{project_id}/decide/claim", {"worker": worker, "trigger": trigger})

    def decide_heartbeat(self, project_id: str, worker: str) -> ApiResult:
        return self._post(f"/projects/{project_id}/decide/heartbeat", {"worker": worker})

    def release_decide(self, project_id: str, worker: str) -> ApiResult:
        return self._post(f"/projects/{project_id}/decide/release", {"worker": worker})

    def _post(self, path: str, payload: dict[str, Any]) -> ApiResult:
        return self._request("POST", path, payload)

    def _request(self, method: str, path: str, payload: dict[str, Any] | None) -> ApiResult:
        response = self.http.request(method, path, json=payload)
        data = response.json() if response.headers.get("content-type", "").startswith("application/json") else None
        return ApiResult(response.status_code, data, response.text)


@pytest.fixture
def http_client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(db, "_db_path", None)
    db.configure(tmp_path / "beebit.db")
    with TestClient(app) as client:
        yield client


@pytest.fixture
def workspace(tmp_path) -> WorkspaceManager:
    return WorkspaceManager(tmp_path / "work")


def _phase(
    outcome: str,
    *,
    rules: list[dict[str, Any]] | None = None,
    zero_outcomes: list[str] | None = None,
) -> str:
    outcomes = {name: 0 for name in zero_outcomes or []}
    outcomes[outcome] = 1
    payload: dict[str, Any] = {"delay": [0, 0], "outcomes": outcomes}
    if rules is not None:
        payload["rules"] = rules
    return json.dumps(payload)


def _config(
    *,
    decide: str,
    execute: str,
    conclude: str | None = None,
    max_steps: int = 1,
    max_workers: int = 1,
    max_project_workers: int | None = None,
    worker_healthcheck: str = "startup_only",
    healthcheck: str | None = None,
    task_types: list[str] | None = None,
) -> DispatchConfig:
    return DispatchConfig.model_validate(
        {
            "server": "in-process",
            "runtime": {
                "interval": 1,
                "max_workers": max_workers,
                "max_running_projects": 1,
                "max_project_workers": max_project_workers or max_workers,
                "healthcheck_timeout": 2,
                "worker_healthcheck": worker_healthcheck,
                "prompt_group": "mock",
            },
            "tasks": {
                "decide": {"timeout": 2, "max_steps": max_steps},
                "execute": {"timeout": 2, "conclude_timeout": 2, "recovery_attempts": 2},
            },
            "workers": [
                {
                    "name": "mock-worker",
                    "type": "mock",
                    "task_types": task_types or ["decide", "execute"],
                    "max_running": max_workers,
                    "priority": 0,
                    "env": {
                        "MOCK_HEALTHCHECK": healthcheck or _phase("ok"),
                        "MOCK_DECIDE": decide,
                        "MOCK_EXECUTE": execute,
                        "MOCK_EXECUTE_CONCLUDE": conclude or _phase("fact"),
                    },
                }
            ],
        }
    )


def _loop(config: DispatchConfig, client: InProcessClient, workspace: WorkspaceManager) -> DispatcherLoop:
    loop = DispatcherLoop.__new__(DispatcherLoop)
    loop.config = config
    loop.client = client
    loop.workspace = workspace
    loop.recovery = StepRecoveryStore(workspace.root.parent / "recovery")
    loop.agent_settings = AgentSettings(api_key="dummy", model="dummy", base_url="http://dummy")
    loop._agent_settings_signature = None
    loop._refresh_agent_settings = lambda: None
    loop.run_startup_healthchecks = lambda **kwargs: None
    loop.executor = ThreadPoolExecutor(max_workers=config.runtime.max_workers)
    loop.cleanup_executor = ThreadPoolExecutor(max_workers=1)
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
    loop._startup_healthchecks_checked = True
    loop._settings_checked = True
    return loop


def _dispatch_and_wait(loop: DispatcherLoop, timeout: float = 15) -> None:
    loop._reap_futures()
    summaries = loop.client.list_projects()
    loop._initialize_decide_checkpoints(summaries)
    loop._refresh_runtime_projects(summaries)
    loop._cancel_inactive_tasks(summaries)
    loop._queue_workspace_cleanups(summaries)
    loop._dispatch_available(summaries)
    for future in list(loop.futures):
        future.result(timeout=timeout)
    loop._reap_futures()


def _run_until_completed(loop: DispatcherLoop, client: InProcessClient, project_id: str, rounds: int = 30) -> ProjectDetail:
    for _ in range(rounds):
        _dispatch_and_wait(loop)
        project = client.get_project(project_id)
        if project.project.status == "completed":
            return project
    return client.get_project(project_id)


def _create_project(http: TestClient) -> str:
    response = http.post(
        "/projects",
        json={"title": "integration", "origin": "start", "goal": "finish"},
    )
    assert response.status_code == 201
    return response.json()["project"]["id"]


def test_mock_decide_execute_finding_complete_chain(http_client: TestClient, workspace: WorkspaceManager) -> None:
    client = InProcessClient(http_client)
    loop = _loop(
        _config(
            decide=_phase("step", rules=[{"fact_ids_gte": 3, "force": "complete"}]),
            execute=_phase("finding_fact", zero_outcomes=["fact"]),
            max_steps=1,
            max_workers=1,
        ),
        client,
        workspace,
    )
    project_id = _create_project(http_client)
    try:
        final = _run_until_completed(loop, client, project_id)
    finally:
        loop.executor.shutdown(wait=True)
        loop.cleanup_executor.shutdown(wait=True)

    assert final.project.status == "completed"
    assert final.project.decide is None
    assert [goal.id for goal in final.goals] == ["g001"]
    goal = final.goals[0]
    assert goal.status == "completed"
    assert goal.from_ and set(goal.from_) <= {fact.id for fact in final.facts}
    assert goal.completion_description

    assert [step.id for step in final.steps] == ["s001", "s002"]
    assert all(step.to is not None and step.concluded_at for step in final.steps)
    assert len(final.findings) == len(final.steps)
    fact_ids = {fact.id for fact in final.facts}
    for finding in final.findings:
        assert finding.fact_id in fact_ids and finding.fact_id != "origin"
        assert finding.severity == "high" and finding.kind == "mock"
        assert finding.data["step_id"] in {step.id for step in final.steps}
    assert {step.to for step in final.steps} <= {finding.fact_id for finding in final.findings}
    # Findings are projections of execute-produced Facts, linked back through step sources.
    assert all(step.from_ and set(step.from_) <= fact_ids for step in final.steps)


def test_mock_two_executes_run_in_parallel_while_decide_stays_serial(
    http_client: TestClient, workspace: WorkspaceManager
) -> None:
    client = InProcessClient(http_client)
    loop = _loop(
        _config(
            decide=_phase(
                "step",
                rules=[
                    {"fact_ids_gte": 3, "open_steps_empty": True, "force": "complete"},
                    {"open_steps_gte": 1, "force": "noop"},
                ],
            ),
            execute=_phase("finding_fact", zero_outcomes=["fact"]),
            max_steps=2,
            max_workers=2,
        ),
        client,
        workspace,
    )
    project_id = _create_project(http_client)
    try:
        # Round 1: one Decide creates two Steps.
        _dispatch_and_wait(loop)
        project = client.get_project(project_id)
        assert [step.id for step in project.steps] == ["s001", "s002"]
        assert all(step.to is None and step.worker is None for step in project.steps)

        # Round 2: both unclaimed Steps are claimed by two concurrent Execute
        # activities (the Decide checkpoint is unchanged, so no Decide runs).
        loop._reap_futures()
        summaries = client.list_projects()
        loop._initialize_decide_checkpoints(summaries)
        loop._refresh_runtime_projects(summaries)
        loop._dispatch_available(summaries)
        in_flight = list(loop.futures.values())
        assert {task.task_type for task in in_flight} == {"execute"}
        assert {task.step_id for task in in_flight} == {"s001", "s002"}
        assert len(in_flight) == 2
        for future in list(loop.futures):
            future.result(timeout=15)
        loop._reap_futures()

        final = _run_until_completed(loop, client, project_id)
    finally:
        loop.executor.shutdown(wait=True)
        loop.cleanup_executor.shutdown(wait=True)

    assert final.project.status == "completed"
    assert len(final.steps) == 2
    assert len(final.findings) == 2
    assert len(final.facts) == 3


def test_mock_task_healthcheck_healthy_worker_completes(http_client: TestClient, workspace: WorkspaceManager) -> None:
    client = InProcessClient(http_client)
    loop = _loop(
        _config(
            decide=_phase("step", rules=[{"fact_ids_gte": 3, "force": "complete"}]),
            execute=_phase("fact"),
            worker_healthcheck="startup_and_task",
        ),
        client,
        workspace,
    )
    project_id = _create_project(http_client)
    try:
        final = _run_until_completed(loop, client, project_id)
    finally:
        loop.executor.shutdown(wait=True)
        loop.cleanup_executor.shutdown(wait=True)
    assert final.project.status == "completed"
    assert [fact.id for fact in final.facts] == ["origin", "f001", "f002"]


def test_mock_task_healthcheck_failure_cools_down_worker_without_work(http_client: TestClient, workspace: WorkspaceManager) -> None:
    client = InProcessClient(http_client)
    loop = _loop(
        _config(
            decide=_phase("step", rules=[{"fact_ids_gte": 3, "force": "complete"}]),
            execute=_phase("fact"),
            worker_healthcheck="startup_and_task",
            healthcheck=_phase("fail", zero_outcomes=["ok"]),
        ),
        client,
        workspace,
    )
    project_id = _create_project(http_client)
    try:
        _dispatch_and_wait(loop)
        project = client.get_project(project_id)
    finally:
        loop.executor.shutdown(wait=True)
        loop.cleanup_executor.shutdown(wait=True)
    assert project.project.status == "active"
    assert [fact.id for fact in project.facts] == ["origin"]
    assert project.steps == []
    assert project.project.decide is None
    assert "mock-worker" in loop.worker_unhealthy_until


def _failover_config() -> DispatchConfig:
    def worker(name: str, priority: int, healthcheck: str) -> dict:
        return {
            "name": name,
            "type": "mock",
            "task_types": ["decide", "execute"],
            "max_running": 1,
            "priority": priority,
            "env": {
                "MOCK_HEALTHCHECK": healthcheck,
                "MOCK_DECIDE": _phase("step", rules=[{"fact_ids_gte": 3, "force": "complete"}]),
                "MOCK_EXECUTE": _phase("fact"),
            },
        }

    return DispatchConfig.model_validate(
        {
            "server": "in-process",
            "runtime": {
                "interval": 1,
                "max_workers": 1,
                "max_running_projects": 1,
                "max_project_workers": 1,
                "healthcheck_timeout": 2,
                "worker_healthcheck": "startup_and_task",
                "prompt_group": "mock",
            },
            "tasks": {
                "decide": {"timeout": 2, "max_steps": 1},
                "execute": {"timeout": 2, "conclude_timeout": 2},
            },
            "workers": [
                worker("bad", 0, _phase("fail", zero_outcomes=["ok"])),
                worker("good", 1, _phase("ok")),
            ],
        }
    )


def test_unhealthy_worker_fails_over_to_healthy_worker(http_client: TestClient, workspace: WorkspaceManager) -> None:
    client = InProcessClient(http_client)
    loop = _loop(_failover_config(), client, workspace)
    project_id = _create_project(http_client)
    try:
        _dispatch_and_wait(loop)
        assert "bad" in loop.worker_unhealthy_until
        project = client.get_project(project_id)
        assert project.project.status == "active"
        # bad is cooling down; good takes over the Decide claim
        _dispatch_and_wait(loop)
        project = client.get_project(project_id)
        assert project.steps and project.steps[0].creator == "good"
        assert project.project.status == "active"
    finally:
        loop.executor.shutdown(wait=True)
        loop.cleanup_executor.shutdown(wait=True)
