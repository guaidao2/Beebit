"""HTTP API models for Beebit's FGS graph.

FGS = Fact / Goal / Step.  Facts are the confirmed world state, Goals are the
completion conditions (a top-level Goal plus optional Sub Goals) and Steps are
the causal actions that turn existing Facts into new Facts.  Findings are
valuable discoveries (a vulnerability, a credential, a flag, ...), zero or more
per Fact, always tied to the Fact that confirmed them.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from beebit.agent.settings import AgentSettings


def _required_text(value: str, field: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError(f"{field} must not be empty")
    return text


class Settings(BaseModel):
    # step_timeout / decide_timeout are lease-expiry seconds used by the
    # server to expire stale step and decide claims.
    step_timeout: int = Field(ge=5)
    decide_timeout: int = Field(ge=5)
    agent: AgentSettings = Field(default_factory=AgentSettings)
    api_key_configured: bool = False
    api_key_hint: str = ""


class SettingsUpdate(BaseModel):
    step_timeout: int = Field(ge=5)
    decide_timeout: int = Field(ge=5)
    agent: AgentSettings = Field(default_factory=AgentSettings)
    clear_api_key: bool = False


class TestSettingsRequest(BaseModel):
    agent: AgentSettings | None = None
    timeout: int = Field(default=30, ge=5, le=120)


class TestSettingsResponse(BaseModel):
    ok: bool
    latency: float = 0.0
    model: str = ""
    detail: str = ""


class Fact(BaseModel):
    id: str
    description: str


class Goal(BaseModel):
    """A completion condition.  Top-level goals have no parent."""

    id: str
    description: str
    parent_goal_id: str | None = None
    status: Literal["active", "completed", "canceled"] = "active"
    priority: int = 0
    created_at: str
    completed_at: str | None = None
    completion_description: str | None = None
    completed_by: str | None = None
    from_: list[str] = Field(default_factory=list, alias="from")

    model_config = {"populate_by_name": True}


class Step(BaseModel):
    """A causal process: from existing Facts, produce a new Fact."""

    id: str
    from_: list[str] = Field(alias="from")
    to: str | None = None
    description: str
    goal_id: str | None = None
    priority: int = 0
    creator: str
    worker: str | None = None
    last_heartbeat_at: str | None = None
    created_at: str
    concluded_at: str | None = None
    abandoned: bool = False

    model_config = {"populate_by_name": True}


SEVERITIES = ("critical", "high", "medium", "low", "info")


class FindingInput(BaseModel):
    title: str
    description: str
    severity: Literal["critical", "high", "medium", "low", "info"] = "info"
    kind: str = "finding"
    data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("title", "description", "kind")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        return _required_text(value, "finding field")


class Finding(FindingInput):
    id: str
    fact_id: str | None = None
    created_at: str


class Hint(BaseModel):
    id: str
    content: str
    creator: str
    created_at: str


class ProjectDecide(BaseModel):
    """Project-level Decide lease."""

    worker: str
    trigger: str
    started_at: str
    last_heartbeat_at: str


class ProjectMeta(BaseModel):
    id: str
    title: str
    status: Literal["active", "stopped", "completed"]
    created_at: str
    decide: ProjectDecide | None = None


class ProjectSummary(ProjectMeta):
    fact_count: int
    goal_count: int
    active_goal_count: int
    step_count: int
    open_step_count: int
    working_step_count: int
    unclaimed_step_count: int
    finding_count: int
    hint_count: int


class ProjectDetail(BaseModel):
    project: ProjectMeta
    facts: list[Fact]
    goals: list[Goal]
    steps: list[Step]
    findings: list[Finding]
    hints: list[Hint]


class CreateHintInline(BaseModel):
    content: str
    creator: str

    @field_validator("content", "creator")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        return _required_text(value, "hint field")


class CreateProjectRequest(BaseModel):
    title: str
    origin: str
    goal: str
    hints: list[CreateHintInline] | None = None

    @field_validator("title", "origin", "goal")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        return _required_text(value, "project field")


class CreateHintRequest(BaseModel):
    content: str
    creator: str

    @field_validator("content", "creator")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        return _required_text(value, "hint field")


class CreateGoalRequest(BaseModel):
    description: str
    creator: str
    parent_goal_id: str | None = None
    priority: int = 0

    @field_validator("description", "creator")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        return _required_text(value, "goal field")


class UpdateGoalRequest(BaseModel):
    priority: int | None = None
    description: str | None = None

    @field_validator("description")
    @classmethod
    def validate_description(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _required_text(value, "description")


class CompleteGoalRequest(BaseModel):
    from_: list[str] = Field(alias="from", min_length=1)
    description: str
    worker: str

    model_config = {"populate_by_name": True}

    @field_validator("description", "worker")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        return _required_text(value, "completion field")

    @field_validator("from_")
    @classmethod
    def validate_fact_ids(cls, value: list[str]) -> list[str]:
        cleaned = []
        for item in value:
            text = item.strip()
            if not text:
                raise ValueError("fact ids must not be empty")
            cleaned.append(text)
        return cleaned


class CreateStepRequest(BaseModel):
    from_: list[str] = Field(alias="from", min_length=1)
    description: str
    creator: str
    worker: str | None = None
    goal_id: str | None = None
    priority: int = 0

    model_config = {"populate_by_name": True}

    @field_validator("description", "creator", "worker")
    @classmethod
    def validate_non_empty_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _required_text(value, "step field")

    @field_validator("from_")
    @classmethod
    def validate_fact_ids(cls, value: list[str]) -> list[str]:
        cleaned = []
        for item in value:
            text = item.strip()
            if not text:
                raise ValueError("fact ids must not be empty")
            cleaned.append(text)
        return cleaned


class UpdateStepRequest(BaseModel):
    priority: int | None = None
    goal_id: str | None = None
    abandoned: bool | None = None


class HeartbeatRequest(BaseModel):
    worker: str

    @field_validator("worker")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        return _required_text(value, "worker")


class DecideClaimRequest(BaseModel):
    worker: str
    trigger: str

    @field_validator("worker", "trigger")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        return _required_text(value, "claim field")


class ConcludeRequest(BaseModel):
    worker: str
    description: str
    finding: FindingInput | None = None
    findings: list[FindingInput] | None = None

    @field_validator("worker", "description")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        return _required_text(value, "conclude field")

    @model_validator(mode="after")
    def validate_finding_forms(self):
        if self.finding is not None and self.findings is not None:
            raise ValueError("provide either finding or findings, not both")
        return self

    def finding_items(self) -> list[FindingInput]:
        if self.findings is not None:
            return list(self.findings)
        return [self.finding] if self.finding is not None else []


class ConcludeResponse(BaseModel):
    fact: Fact
    step: Step
    finding: Finding | None = None
    findings: list[Finding] = Field(default_factory=list)


class UpdateProjectStatusRequest(BaseModel):
    status: Literal["active", "stopped"]


class UpdateProjectTitleRequest(BaseModel):
    title: str

    @field_validator("title")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        return _required_text(value, "title")


class ReopenRequest(BaseModel):
    description: str
    creator: str

    @field_validator("description", "creator")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        return _required_text(value, "reopen field")


class ReopenResponse(BaseModel):
    project: ProjectMeta
    fact: Fact
