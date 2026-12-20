from __future__ import annotations

import logging
import time

from beebit.agent.graph import write_snapshot
from beebit.agent.settings import AgentSettings
from beebit.agent.tools import DECIDE_TOOL_NAMES
from beebit.dispatcher.config import DispatchConfig, WorkerConfig
from beebit.dispatcher.contracts import parse_json_output, validate_decide_payload
from beebit.dispatcher.prompting import format_fact_ids, format_open_steps, load_prompt, render_prompt
from beebit.dispatcher.protocol.client import BeebitClient
from beebit.dispatcher.runtime.cancellation import TaskCancellation
from beebit.dispatcher.runtime.heartbeat import HeartbeatLease
from beebit.dispatcher.runtime.workspace import WorkspaceManager
from beebit.dispatcher.tasks.common import (
    best_effort_release_decide,
    cancel_reason,
    did_timeout,
    preview,
    project_graph_snapshot,
    task_healthcheck_enabled,
)
from beebit.dispatcher.tasks.session import WorkerSession
from beebit.server.models import ProjectDetail

LOG = logging.getLogger(__name__)


def decide_tool_outcome(decision: dict | None) -> str | None:
    """Map a tool-driven Decide run to the dispatcher outcome.

    Returns ``None`` when the run made no graph write through its tools, in
    which case the caller falls back to the validated JSON plan contract (used
    by mock workers and kept as a compatibility path).
    """
    if not isinstance(decision, dict) or not decision.get("used_tools"):
        return None
    completed = decision.get("completed_goals")
    if isinstance(completed, list) and completed:
        return "continue"
    return "success"


def validate_mutations_against_graph(mutations: dict, project: ProjectDetail) -> None:
    """Reject stale or causally invalid graph edits before the first API write."""
    fact_ids = {fact.id for fact in project.facts}
    goals = {goal.id: goal for goal in project.goals}
    steps = {step.id: step for step in project.steps}

    for step_data in mutations.get("steps", []):
        unknown_facts = set(step_data["from"]) - fact_ids
        if unknown_facts:
            raise ValueError(f"step references unknown facts: {', '.join(sorted(unknown_facts))}")
        goal_id = step_data.get("goal_id")
        if goal_id is not None and (goal_id not in goals or goals[goal_id].status != "active"):
            raise ValueError(f"step references inactive or unknown goal: {goal_id}")

    for update in mutations.get("step_updates", []):
        step = steps.get(update["id"])
        if step is None:
            raise ValueError(f"step update references unknown step: {update['id']}")
        if step.to is not None or step.concluded_at is not None or step.abandoned:
            raise ValueError(f"step update references closed step: {update['id']}")
        if step.worker is not None:
            raise ValueError(f"step update references claimed step: {update['id']}")

    for change in mutations.get("sub_goals", []):
        if change["action"] == "create":
            parent_id = change.get("parent_goal_id")
            if parent_id is not None and (parent_id not in goals or goals[parent_id].status != "active"):
                raise ValueError(f"sub-goal references inactive or unknown parent: {parent_id}")
            continue
        goal = goals.get(change["id"])
        if goal is None or goal.status != "active" or goal.parent_goal_id is None:
            raise ValueError(f"cannot delete goal: {change['id']}")
        if any(candidate.parent_goal_id == goal.id for candidate in project.goals):
            raise ValueError(f"cannot delete goal with children: {goal.id}")
        if any(step.goal_id == goal.id for step in project.steps):
            raise ValueError(f"cannot delete goal referenced by steps: {goal.id}")


def run_decide_task(
    config: DispatchConfig,
    client: BeebitClient,
    workspace: WorkspaceManager,
    agent_settings: AgentSettings,
    project: ProjectDetail,
    worker: WorkerConfig,
    cancellation: TaskCancellation,
) -> str:
    """Run one Decide activity. Every Decide run starts from a clean context.

    The worker session uses a fresh run id, so Decide never resumes an earlier
    transcript. Its only shared memory is the FGS graph.
    """
    task_started = time.perf_counter()
    session = WorkerSession(
        config,
        workspace,
        project.project.id,
        worker,
        agent_settings,
        task_type="decide",
    )
    lease = HeartbeatLease.for_decide(client, project.project.id, worker.name, config.runtime.interval)
    lease.start()
    session.attach(lease, cancellation)
    try:
        if task_healthcheck_enabled(config):
            LOG.info(
                "checking agent model project=%s worker=%s timeout=%ss",
                project.project.id, worker.name, config.runtime.healthcheck_timeout,
            )
            health = session.ping(config.runtime.healthcheck_timeout)
            if cancellation.is_cancelled:
                return "cancelled"
            if lease.failure is not None:
                return "failed"
            if not health.ok:
                LOG.warning("agent model unhealthy project=%s worker=%s detail=%s", project.project.id, worker.name, health.detail)
                return "unhealthy"

        open_steps = [
            {
                "id": step.id,
                "from": list(step.from_),
                "description": step.description,
                "goal_id": step.goal_id,
                "priority": step.priority,
            }
            for step in project.steps
            if step.to is None and step.concluded_at is None and not step.abandoned
        ]
        allowed_fact_ids = [fact.id for fact in project.facts]
        active_goal_ids = [goal.id for goal in project.goals if goal.status == "active" and goal.parent_goal_id is None]
        write_snapshot(session.workspace_path, project_graph_snapshot(project))
        prompt = render_prompt(
            load_prompt(config.runtime.prompt_group, "decide.md"),
            {
                "fact_ids": format_fact_ids(allowed_fact_ids),
                "goal_ids": format_fact_ids(active_goal_ids),
                "open_steps": format_open_steps(open_steps),
                "max_steps": str(config.tasks.decide.max_steps),
            },
        )

        execute_started = time.perf_counter()
        is_native = worker.type == "native"
        result = session.run(
            prompt,
            phase="decide_execute",
            timeout=config.tasks.decide.timeout,
            tools=True,
            allowed_tools=set(DECIDE_TOOL_NAMES) if is_native else None,
        )
        execute_ms = int((time.perf_counter() - execute_started) * 1000)
        total_ms = int((time.perf_counter() - task_started) * 1000)

        cancelled = cancel_reason(result, cancellation)
        if cancelled is not None:
            LOG.info("decide cancelled project=%s worker=%s reason=%s execute_ms=%s", project.project.id, worker.name, cancelled, execute_ms)
            return "cancelled"
        if lease.failure is not None:
            LOG.warning("heartbeat lost during decide project=%s worker=%s status=%s", project.project.id, worker.name, lease.failure.status_code)
            return "failed"
        if did_timeout(result):
            LOG.warning(
                "decide timed out project=%s worker=%s execute_ms=%s total_ms=%s stdout_preview=%s",
                project.project.id, worker.name, execute_ms, total_ms, preview(result.stdout),
            )
            return "failed"
        if result.returncode != 0:
            LOG.warning(
                "decide agent failed project=%s worker=%s code=%s execute_ms=%s total_ms=%s stderr_preview=%s",
                project.project.id, worker.name, result.returncode, execute_ms, total_ms, preview(result.stderr),
            )
            return "failed"

        # Preferred path: Decide changed the graph directly through its tools
        # (add_step / update_step / abandon_step / add_subgoal / delete_subgoal /
        # complete_goal).  The server already validated and applied each call.
        tool_outcome = decide_tool_outcome(result.decision)
        if tool_outcome is not None:
            decision = result.decision or {}
            LOG.info(
                "decide applied graph changes via tools project=%s worker=%s outcome=%s mutations=%s execute_ms=%s total_ms=%s",
                project.project.id, worker.name, tool_outcome,
                decision.get("mutations"), execute_ms, total_ms,
            )
            return tool_outcome

        # Compatibility path: the final message contains a JSON plan that the
        # dispatcher validates against the snapshot and applies via the API.
        try:
            payload = parse_json_output(session.response_text(result))
            kind, data = validate_decide_payload(
                payload,
                open_steps_empty=not open_steps,
                max_steps=config.tasks.decide.max_steps,
            )
        except Exception as exc:
            LOG.warning(
                "decide parse failed project=%s worker=%s error=%s execute_ms=%s total_ms=%s stdout_preview=%s",
                project.project.id, worker.name, exc, execute_ms, total_ms, preview(result.stdout),
            )
            return "failed"
        if kind == "rejected":
            LOG.warning("decide rejected project=%s worker=%s execute_ms=%s total_ms=%s", project.project.id, worker.name, execute_ms, total_ms)
            return "rejected"
        if kind == "complete":
            goal_id = data["goal_id"]
            response = client.complete_goal(project.project.id, goal_id, data["from"], data["description"], worker.name)
            if response.status_code == 403:
                LOG.info("project became inactive during decide complete project=%s worker=%s", project.project.id, worker.name)
                return "success"
            if not response.ok:
                LOG.warning(
                    "complete goal failed project=%s goal=%s status=%s body=%s",
                    project.project.id, goal_id, response.status_code, response.text[:500],
                )
                return "failed"
            LOG.info(
                "goal completed project=%s goal=%s worker=%s from=%s execute_ms=%s total_ms=%s",
                project.project.id, goal_id, worker.name, data["from"], execute_ms, total_ms,
            )
            # A project may have more active Goals. Force a clean Decide run so
            # the next completion condition is evaluated from the updated graph.
            return "continue"

        if kind == "mutations":
            try:
                validate_mutations_against_graph(data, project)
            except ValueError as exc:
                LOG.warning("decide graph mutation invalid project=%s error=%s", project.project.id, exc)
                return "failed"
            requested = 0
            applied = 0
            became_inactive = False

            for step_data in data.get("steps", []):
                requested += 1
                response = client.create_step(
                    project.project.id,
                    step_data["from"],
                    step_data["description"],
                    worker.name,
                    goal_id=step_data.get("goal_id"),
                    priority=step_data.get("priority", 0),
                )
                if response.status_code == 403:
                    became_inactive = True
                    break
                if response.ok:
                    applied += 1
                else:
                    LOG.warning("create step failed project=%s status=%s body=%s", project.project.id, response.status_code, response.text[:500])

            if not became_inactive:
                for update in data.get("step_updates", []):
                    requested += 1
                    if update.get("action") == "abandon":
                        response = client.update_step(project.project.id, update["id"], abandoned=True)
                    else:
                        response = client.update_step(project.project.id, update["id"], priority=update["priority"])
                    if response.status_code == 403:
                        became_inactive = True
                        break
                    if response.ok:
                        applied += 1
                    else:
                        LOG.warning("update step failed project=%s step=%s status=%s", project.project.id, update.get("id"), response.status_code)

            if not became_inactive:
                for sub_goal in data.get("sub_goals", []):
                    requested += 1
                    if sub_goal["action"] == "create":
                        response = client.create_goal(
                            project.project.id,
                            sub_goal["description"],
                            worker.name,
                            parent_goal_id=sub_goal.get("parent_goal_id"),
                            priority=sub_goal.get("priority", 0),
                        )
                    else:
                        response = client.delete_goal(project.project.id, sub_goal["id"])
                    if response.status_code == 403:
                        became_inactive = True
                        break
                    if response.ok:
                        applied += 1
                    else:
                        LOG.warning("sub-goal change failed project=%s status=%s", project.project.id, response.status_code)

            LOG.info(
                "decide finished project=%s worker=%s applied=%s/%s execute_ms=%s total_ms=%s",
                project.project.id, worker.name, applied, requested, execute_ms, total_ms,
            )
            if became_inactive:
                return "success"
            return "success" if applied == requested else "failed"

        LOG.info("decide finished without graph change project=%s worker=%s execute_ms=%s total_ms=%s", project.project.id, worker.name, execute_ms, total_ms)
        return "success"
    except Exception:
        LOG.exception("decide task crashed project=%s worker=%s", project.project.id, worker.name)
        return "failed"
    finally:
        lease.stop()
        session.close()
        best_effort_release_decide(client, project.project.id, worker.name)
