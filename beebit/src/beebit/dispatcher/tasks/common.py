from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from beebit.dispatcher.config import DispatchConfig
from beebit.dispatcher.protocol.client import BeebitClient
from beebit.dispatcher.runtime.process import ProcessResult
from beebit.server.models import ProjectDetail

LOG = logging.getLogger(__name__)
LOG_PREVIEW_LIMIT = 1200


@dataclass(slots=True)
class ConcludeWriteResult:
    status: str
    fact_id: str | None = None


def preview(text: str, limit: int = LOG_PREVIEW_LIMIT) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return compact[:limit] + "..."


def did_timeout(result: ProcessResult) -> bool:
    return not result.cancelled and (result.timed_out or result.returncode in (124, 137))


def cancel_reason(result: ProcessResult, cancellation=None) -> str | None:
    if result.cancelled:
        return result.cancel_reason or "cancelled"
    if cancellation is not None:
        return cancellation.reason
    return None


def task_healthcheck_enabled(config: DispatchConfig) -> bool:
    return config.runtime.worker_healthcheck == "startup_and_task"


def project_graph_snapshot(project: ProjectDetail) -> dict[str, Any]:
    """The structured FGS snapshot read by the agent's ``graph`` tool."""
    return {
        "project": {
            "id": project.project.id,
            "title": project.project.title,
            "status": project.project.status,
        },
        "facts": [{"id": fact.id, "description": fact.description} for fact in project.facts],
        "goals": [
            {
                "id": goal.id,
                "description": goal.description,
                "parent_goal_id": goal.parent_goal_id,
                "status": goal.status,
                "priority": goal.priority,
                "from": list(goal.from_),
                "completion_description": goal.completion_description,
                "completed_by": goal.completed_by,
            }
            for goal in project.goals
        ],
        "steps": [
            {
                "id": step.id,
                "from": list(step.from_),
                "to": step.to,
                "description": step.description,
                "goal_id": step.goal_id,
                "priority": step.priority,
                "creator": step.creator,
                "worker": step.worker,
                "abandoned": step.abandoned,
                "concluded_at": step.concluded_at,
            }
            for step in project.steps
        ],
        "findings": [
            {
                "id": finding.id,
                "title": finding.title,
                "description": finding.description,
                "severity": finding.severity,
                "kind": finding.kind,
                "data": finding.data,
                "fact_id": finding.fact_id,
            }
            for finding in project.findings
        ],
        "hints": [
            {
                "id": hint.id,
                "content": hint.content,
                "creator": hint.creator,
                "created_at": hint.created_at,
            }
            for hint in project.hints
        ],
    }


def best_effort_release(client: BeebitClient, project_id: str, step_id: str, worker_name: str) -> None:
    response = client.release_step(project_id, step_id, worker_name)
    if not response.ok and response.status_code not in (403, 409):
        LOG.warning(
            "step release failed project=%s step=%s worker=%s status=%s",
            project_id,
            step_id,
            worker_name,
            response.status_code,
        )
    elif response.ok:
        LOG.info("released step project=%s step=%s worker=%s", project_id, step_id, worker_name)


def best_effort_release_decide(client: BeebitClient, project_id: str, worker_name: str) -> None:
    response = client.release_decide(project_id, worker_name)
    if not response.ok and response.status_code not in (403, 409):
        LOG.warning(
            "decide release failed project=%s worker=%s status=%s",
            project_id,
            worker_name,
            response.status_code,
        )
    elif response.ok:
        LOG.info("released decide project=%s worker=%s", project_id, worker_name)


def conclude_step(
    client: BeebitClient,
    project_id: str,
    step_id: str,
    worker_name: str,
    description: str,
    *,
    findings: list[dict[str, Any]] | None = None,
    source: str,
    phase_ms: int,
    total_ms: int | None = None,
) -> ConcludeWriteResult:
    """Write one validated Execute result (Fact + optional Findings) to the server.

    Returns one of ``success``, ``closed`` (the step was already concluded, e.g.
    a retried commit whose first request succeeded), ``inactive`` or ``failed``.
    """
    response = client.conclude(project_id, step_id, worker_name, description, findings=findings)
    if response.ok:
        fact_id: str | None = None
        if isinstance(response.data, dict):
            fact = response.data.get("fact")
            if isinstance(fact, dict):
                candidate = fact.get("id")
                if isinstance(candidate, str) and candidate:
                    fact_id = candidate
        if total_ms is None:
            LOG.info(
                "step concluded project=%s step=%s worker=%s source=%s phase_ms=%s fact=%s",
                project_id, step_id, worker_name, source, phase_ms, fact_id,
            )
        else:
            LOG.info(
                "step concluded project=%s step=%s worker=%s source=%s phase_ms=%s total_ms=%s fact=%s",
                project_id, step_id, worker_name, source, phase_ms, total_ms, fact_id,
            )
        return ConcludeWriteResult(status="success", fact_id=fact_id)
    if response.status_code == 409:
        LOG.info(
            "step already closed during conclude project=%s step=%s worker=%s status=409",
            project_id, step_id, worker_name,
        )
        return ConcludeWriteResult(status="closed", fact_id=None)
    if response.status_code == 403:
        LOG.info(
            "project became inactive during conclude project=%s step=%s worker=%s",
            project_id, step_id, worker_name,
        )
        return ConcludeWriteResult(status="inactive", fact_id=None)
    LOG.warning(
        "conclude write failed project=%s step=%s worker=%s status=%s body=%s",
        project_id, step_id, worker_name, response.status_code, response.text[:500],
    )
    return ConcludeWriteResult(status="failed", fact_id=None)
