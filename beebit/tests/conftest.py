from __future__ import annotations

from dataclasses import dataclass, field

from beebit.dispatcher.config import DispatchConfig
from beebit.dispatcher.protocol.client import ApiResult
from beebit.server.models import Fact, Finding, Goal, Hint, ProjectDetail, ProjectMeta, Step


def make_config() -> DispatchConfig:
    return DispatchConfig.model_validate(
        {
            "server": "http://127.0.0.1:8000",
            "runtime": {
                "interval": 60,
                "max_workers": 2,
                "max_running_projects": 1,
                "max_project_workers": 2,
                "healthcheck_timeout": 5,
                "prompt_group": "default",
            },
            "tasks": {
                "decide": {"timeout": 10, "max_steps": 3},
                "execute": {"timeout": 10, "conclude_timeout": 5},
            },
            "workers": [
                {
                    "name": "test-worker",
                    "type": "mock",
                    "task_types": ["decide", "execute"],
                    "max_running": 1,
                    "priority": 0,
                }
            ],
        }
    )


def make_goal(goal_id: str = "g001", **overrides) -> Goal:
    payload = {
        "id": goal_id,
        "description": "finish",
        "parent_goal_id": None,
        "status": "active",
        "priority": 0,
        "created_at": "2026-01-01T00:00:00Z",
        "from": [],
    }
    payload.update(overrides)
    return Goal.model_validate(payload)


def make_step(step_id: str = "s001", **overrides) -> Step:
    payload = {
        "id": step_id,
        "from": ["origin"],
        "description": "investigate",
        "goal_id": "g001",
        "priority": 0,
        "creator": "decide",
        "worker": None,
        "created_at": "2026-01-01T00:00:02Z",
    }
    payload.update(overrides)
    return Step.model_validate(payload)


def make_project(
    *,
    steps: list[Step] | None = None,
    goals: list[Goal] | None = None,
    findings: list[Finding] | None = None,
    facts: list[Fact] | None = None,
) -> ProjectDetail:
    return ProjectDetail(
        project=ProjectMeta(
            id="proj_001",
            title="test",
            status="active",
            created_at="2026-01-01T00:00:00Z",
        ),
        facts=facts
        or [
            Fact(id="origin", description="start"),
            Fact(id="f001", description="known fact"),
        ],
        goals=goals or [make_goal()],
        steps=steps or [],
        findings=findings or [],
        hints=[
            Hint(
                id="h001",
                content="use the clue",
                creator="human",
                created_at="2026-01-01T00:00:01Z",
            )
        ],
    )


class FakeLease:
    def __init__(self) -> None:
        self.failure = None
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def attach_process(self, _process) -> None:
        return None


@dataclass
class FakeClient:
    project: ProjectDetail
    concluded: list[tuple] = field(default_factory=list)
    completed_goals: list[tuple] = field(default_factory=list)
    created_steps: list[tuple] = field(default_factory=list)
    updated_steps: list[tuple] = field(default_factory=list)
    created_goals: list[tuple] = field(default_factory=list)
    deleted_goals: list[tuple] = field(default_factory=list)
    released: list[tuple] = field(default_factory=list)
    released_decides: list[tuple] = field(default_factory=list)
    claimed_steps: list[tuple] = field(default_factory=list)
    concluded_result: ApiResult | None = None

    def get_project(self, _project_id: str) -> ProjectDetail:
        return self.project

    def conclude(self, project_id: str, step_id: str, worker: str, description: str, *, findings=None) -> ApiResult:
        self.concluded.append((project_id, step_id, worker, description, findings))
        if self.concluded_result is not None:
            return self.concluded_result
        return ApiResult(200, {"fact": {"id": "f999"}})

    def complete_goal(self, project_id: str, goal_id: str, from_ids: list[str], description: str, worker: str) -> ApiResult:
        self.completed_goals.append((project_id, goal_id, from_ids, description, worker))
        return ApiResult(200, {})

    def create_step(self, project_id: str, from_ids: list[str], description: str, creator: str, *, goal_id=None, priority: int = 0) -> ApiResult:
        self.created_steps.append((project_id, from_ids, description, creator, goal_id, priority))
        return ApiResult(201, {})

    def update_step(self, project_id: str, step_id: str, *, priority=None, goal_id=None, abandoned=None) -> ApiResult:
        self.updated_steps.append((project_id, step_id, priority, goal_id, abandoned))
        return ApiResult(200, {})

    def create_goal(self, project_id: str, description: str, creator: str, *, parent_goal_id=None, priority: int = 0) -> ApiResult:
        self.created_goals.append((project_id, description, creator, parent_goal_id, priority))
        return ApiResult(201, {})

    def delete_goal(self, project_id: str, goal_id: str) -> ApiResult:
        self.deleted_goals.append((project_id, goal_id))
        return ApiResult(204, None, "")

    def release_step(self, project_id: str, step_id: str, worker: str) -> ApiResult:
        self.released.append((project_id, step_id, worker))
        return ApiResult(200, {})

    def release_decide(self, project_id: str, worker: str) -> ApiResult:
        self.released_decides.append((project_id, worker))
        return ApiResult(200, {})

    def step_heartbeat(self, project_id: str, step_id: str, worker: str) -> ApiResult:
        self.claimed_steps.append((project_id, step_id, worker))
        return ApiResult(200, {})

    def decide_heartbeat(self, _project_id: str, _worker: str) -> ApiResult:
        return ApiResult(200, {})

    def claim_decide(self, _project_id: str, _worker: str, _trigger: str) -> ApiResult:
        return ApiResult(200, {})
