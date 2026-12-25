from __future__ import annotations

import logging
import time
from pathlib import Path

from beebit.agent.graph import write_snapshot
from beebit.agent.settings import AgentSettings
from beebit.dispatcher.config import DispatchConfig, WorkerConfig
from beebit.dispatcher.contracts import (
    parse_json_output,
    validate_execute_payload,
    validate_submission,
)
from beebit.dispatcher.output_parser import serialization_diagnostic
from beebit.dispatcher.prompting import load_prompt, render_prompt
from beebit.dispatcher.protocol.client import BeebitClient
from beebit.dispatcher.runtime.cancellation import TaskCancellation
from beebit.dispatcher.runtime.heartbeat import HeartbeatLease
from beebit.dispatcher.runtime.step_recovery import StepRecoveryStore, worker_identity
from beebit.dispatcher.runtime.workspace import WorkspaceManager
from beebit.dispatcher.tasks.common import (
    best_effort_release,
    cancel_reason,
    conclude_step,
    did_timeout,
    preview,
    project_graph_snapshot,
    task_healthcheck_enabled,
)
from beebit.dispatcher.tasks.session import WorkerSession
from beebit.server.models import ProjectDetail, Step

LOG = logging.getLogger(__name__)
READ_ONLY_CONCLUDE_TOOLS = {"graph", "submit_fact"}


def run_execute_task(
    config: DispatchConfig,
    client: BeebitClient,
    workspace: WorkspaceManager,
    agent_settings: AgentSettings,
    project: ProjectDetail,
    step: Step,
    worker: WorkerConfig,
    cancellation: TaskCancellation,
    recovery_store: StepRecoveryStore,
) -> str:
    """Run one Execute activity with a fail-closed Step recovery state machine.

    A Step is never automatically replayed after its action may have run.  If an
    attempt is interrupted, only a read-only summary of the persisted session or
    a replay of an already validated commit payload is allowed.
    """
    pid = project.project.id
    identity = worker_identity(worker, agent_settings)
    record = recovery_store.for_step(project, step)
    if record is not None and record.get("worker_identity") not in (None, identity):
        if record.get("status") != "done":
            record.update(
                status="needs_attention",
                reason="worker_identity_changed",
                retry_after=0,
                last_outcome="identity_changed",
            )
            recovery_store.save(record)
        best_effort_release(client, pid, step.id, worker.name)
        LOG.error(
            "step recovery needs attention: worker/model identity changed project=%s step=%s",
            pid, step.id,
        )
        return "needs_attention"
    if record is not None and not recovery_store.ready(record):
        # The scheduler filters these; never replay the original action here.
        best_effort_release(client, pid, step.id, worker.name)
        return str(record.get("status") or "needs_attention")
    if record is None:
        record = {
            "project_id": pid,
            "step_id": step.id,
            "status": "running",
            "instance": [project.project.created_at, step.created_at],
            "worker": worker.name,
            "worker_identity": identity,
            "session": None,
            "payload": None,
            "summary_attempts": 0,
            "commit_attempts": 0,
            "created_at": time.time(),
            "retry_after": 0,
            "last_outcome": "running",
        }
        # Saved before any environment action: a crash leaves a clear record.
        recovery_store.save(record)

    def checkpoint(**updates):
        record.update(updates)
        recovery_store.save(record)

    try:
        result = _run_execute_once(
            config, client, workspace, agent_settings, project, step, worker,
            cancellation, record=record, checkpoint=checkpoint,
        )
    except Exception:
        LOG.exception("execute task crashed project=%s step=%s", pid, step.id)
        best_effort_release(client, pid, step.id, worker.name)
        result = "failed"

    if result == "success":
        checkpoint(status="done")
        return "success"
    if result == "rejected":
        checkpoint(status="needs_attention", reason="rejected", retry_after=0, last_outcome=result)
        LOG.error("step was rejected by the model; manual attention required project=%s step=%s", pid, step.id)
        return "rejected"

    if record.get("payload"):
        pending = "commit_pending"
        attempts = record.get("commit_attempts", 0)
    elif record.get("session") and Path(str(record["session"])).is_file():
        pending = "summary_pending"
        attempts = record.get("summary_attempts", 0)
    else:
        pending, attempts = "needs_attention", 0

    if attempts >= config.tasks.execute.recovery_attempts:
        pending = "needs_attention"
    delay = 0 if result == "cancelled" else min(300, 5 * (2 ** min(attempts, 6)))
    checkpoint(status=pending, retry_after=time.time() + delay, last_outcome=result)
    LOG.log(
        logging.ERROR if pending == "needs_attention" else logging.INFO,
        "step recovery state project=%s step=%s status=%s attempts=%s retry_in=%ss (original action is never replayed)",
        pid, step.id, pending, attempts, delay,
    )
    return "cancelled" if result == "cancelled" else pending


def _run_execute_once(
    config: DispatchConfig,
    client: BeebitClient,
    workspace: WorkspaceManager,
    agent_settings: AgentSettings,
    project: ProjectDetail,
    step: Step,
    worker: WorkerConfig,
    cancellation: TaskCancellation,
    *,
    record: dict,
    checkpoint,
) -> str:
    pid = project.project.id
    sid = step.id
    lease = HeartbeatLease.for_step(client, pid, sid, worker.name, config.runtime.interval)
    lease.start()
    session = WorkerSession(
        config, workspace, pid, worker, agent_settings,
        task_type="execute", run_id=f"execute-{sid}",
    )
    session.attach(lease, cancellation)
    try:
        if cancellation.is_cancelled or project.project.status != "active":
            return "cancelled"

        # 1. A validated payload is already known: only replay the commit.
        if record.get("payload"):
            checkpoint(commit_attempts=record.get("commit_attempts", 0) + 1)
            _, data = validate_execute_payload({"accepted": True, "data": record["payload"]})
            if data is None:
                return "failed"
            outcome = conclude_step(
                client, pid, sid, worker.name, data["description"],
                findings=data.get("findings"), source="commit_replay", phase_ms=0,
            )
            if outcome.status in ("success", "closed"):
                return "success"
            if outcome.status == "inactive":
                return "cancelled"
            return "failed"

        # 2. A persisted session exists: only summarize it (read-only).
        if record.get("session"):
            return _run_conclude_fallback(
                config, client, workspace, agent_settings, project, step, worker,
                lease, cancellation, record=record, checkpoint=checkpoint,
                reason=str(record.get("interruption_reason") or "resuming_pending_summary"),
            )

        if task_healthcheck_enabled(config):
            LOG.info(
                "checking agent model project=%s step=%s worker=%s timeout=%ss",
                pid, sid, worker.name, config.runtime.healthcheck_timeout,
            )
            health = session.ping(config.runtime.healthcheck_timeout)
            if cancellation.is_cancelled:
                return "cancelled"
            if lease.failure is not None:
                return "failed"
            if not health.ok:
                LOG.warning("agent model unhealthy project=%s step=%s detail=%s", pid, sid, health.detail)
                return "unhealthy"

        write_snapshot(session.workspace_path, project_graph_snapshot(project))
        prompt = render_prompt(
            load_prompt(config.runtime.prompt_group, "execute.md"),
            {"step_id": sid, "step_description": step.description},
        )
        execute_started = time.perf_counter()
        first = session.run(prompt, phase="execute", timeout=config.tasks.execute.timeout, tools=True)
        execute_ms = int((time.perf_counter() - execute_started) * 1000)
        if session.has_session:
            checkpoint(session=str(session.session_path))

        cancelled = cancel_reason(first, cancellation)
        if cancelled is not None:
            LOG.info("execute cancelled project=%s step=%s worker=%s reason=%s execute_ms=%s", pid, sid, worker.name, cancelled, execute_ms)
            return "cancelled"
        if lease.failure is not None:
            LOG.warning("heartbeat lost during execute project=%s step=%s worker=%s status=%s", pid, sid, worker.name, lease.failure.status_code)
            return "failed"

        if not did_timeout(first) and first.returncode == 0:
            text = session.response_text(first)
            try:
                if first.submission is not None:
                    kind, data = validate_submission(first.submission)
                else:
                    payload = parse_json_output(text)
                    kind, data = validate_execute_payload(payload)
            except Exception as exc:
                LOG.warning(
                    "execute output invalid project=%s step=%s worker=%s error=%s execute_ms=%s stdout_preview=%s",
                    pid, sid, worker.name, exc, execute_ms, preview(text),
                )
                return _run_conclude_fallback(
                    config, client, workspace, agent_settings, project, step, worker,
                    lease, cancellation, record=record, checkpoint=checkpoint,
                    reason="invalid_response", diagnostic=serialization_diagnostic(text),
                )
            if kind == "rejected":
                LOG.warning("execute rejected project=%s step=%s worker=%s", pid, sid, worker.name)
                return "rejected"
            assert data is not None
            checkpoint(payload=data, status="commit_pending", commit_attempts=1)
            outcome = conclude_step(
                client, pid, sid, worker.name, data["description"],
                findings=data.get("findings"), source="execute", phase_ms=execute_ms,
                total_ms=int((time.perf_counter() - execute_started) * 1000),
            )
            if outcome.status in ("success", "closed"):
                return "success"
            if outcome.status == "inactive":
                return "cancelled"
            return "failed"

        if did_timeout(first):
            LOG.warning("execute timed out project=%s step=%s worker=%s execute_ms=%s", pid, sid, worker.name, execute_ms)
            return _run_conclude_fallback(
                config, client, workspace, agent_settings, project, step, worker,
                lease, cancellation, record=record, checkpoint=checkpoint,
                reason="execution_timeout",
            )

        LOG.warning(
            "execute agent failed project=%s step=%s worker=%s code=%s execute_ms=%s stderr_preview=%s",
            pid, sid, worker.name, first.returncode, execute_ms, preview(first.stderr),
        )
        return "failed"
    finally:
        lease.stop()
        session.close()
        best_effort_release(client, pid, sid, worker.name)


def _interruption_note(reason: str, diagnostic: str = "") -> str:
    if reason == "execution_timeout":
        detail = (
            "The execution deadline was reached and the process was interrupted. "
            "Only execution_timeout means the time budget was reached."
        )
    elif reason == "invalid_response":
        detail = (
            "Your previous final answer failed JSON parsing or schema validation. "
            "Repair the final answer; do not invent results or run new actions."
        )
    else:
        detail = f"Dispatcher interruption reason: {reason}. Do not invent results or run new actions."
    return (
        "\n\nDispatcher interruption note: " + detail +
        " Only summarize results that were already confirmed in this session. "
        "If no new result was verified, state that explicitly. "
        "Do not start new investigations, wait for unfinished commands, or perform more actions."
        + (("\n" + diagnostic) if diagnostic else "")
    )


def _run_conclude_fallback(
    config: DispatchConfig,
    client: BeebitClient,
    workspace: WorkspaceManager,
    agent_settings: AgentSettings,
    project: ProjectDetail,
    step: Step,
    worker: WorkerConfig,
    lease: HeartbeatLease,
    cancellation: TaskCancellation,
    *,
    record: dict,
    checkpoint,
    reason: str,
    diagnostic: str = "",
) -> str:
    """Read-only summary of the persisted Execute session, then commit it once."""
    pid = project.project.id
    sid = step.id
    session = WorkerSession(
        config, workspace, pid, worker, agent_settings,
        task_type="execute", run_id=f"execute-{sid}",
    )
    session.attach(lease, cancellation)
    try:
        if lease.failure is not None:
            return "failed"
        if cancellation.is_cancelled:
            return "cancelled"
        if not session.has_session:
            LOG.warning("conclude fallback has no persisted session project=%s step=%s worker=%s", pid, sid, worker.name)
            return "failed"
        try:
            latest = client.get_project(pid)
        except Exception:
            LOG.exception("conclude fallback could not refresh the latest graph project=%s step=%s", pid, sid)
            return "failed"
        if latest.project.status != "active":
            return "cancelled"
        step_latest = next((candidate for candidate in latest.steps if candidate.id == sid), None)
        if step_latest is None or step_latest.to is not None or step_latest.concluded_at is not None or step_latest.abandoned:
            LOG.info("conclude fallback skipped because step is closed project=%s step=%s", pid, sid)
            return "cancelled"

        write_snapshot(session.workspace_path, project_graph_snapshot(latest))
        prompt = render_prompt(
            load_prompt(config.runtime.prompt_group, "execute_conclude.md"),
            {"step_id": sid, "step_description": step.description},
        )
        prompt += _interruption_note(reason, diagnostic)
        checkpoint(
            status="summary_pending",
            summary_attempts=record.get("summary_attempts", 0) + 1,
            interruption_reason=reason,
        )
        LOG.info(
            "starting read-only conclude fallback project=%s step=%s worker=%s reason=%s",
            pid, sid, worker.name, reason,
        )
        conclude_started = time.perf_counter()
        allowed_tools = READ_ONLY_CONCLUDE_TOOLS if worker.type == "native" else None
        result = session.run(
            prompt, phase="execute_conclude",
            timeout=config.tasks.execute.conclude_timeout, tools=True, allowed_tools=allowed_tools,
        )
        kind = data = None
        for attempt in range(config.tasks.execute.format_retries + 1):
            cancelled = cancel_reason(result, cancellation)
            if cancelled is not None:
                return "cancelled"
            if lease.failure is not None:
                return "failed"
            if did_timeout(result) or result.returncode != 0:
                LOG.warning(
                    "conclude fallback failed project=%s step=%s worker=%s code=%s timed_out=%s error=%s",
                    pid, sid, worker.name, result.returncode, result.timed_out,
                    (result.error or "")[:500],
                )
                return "failed"
            text = session.response_text(result)
            try:
                if result.submission is not None:
                    kind, data = validate_submission(result.submission)
                else:
                    payload = parse_json_output(text)
                    kind, data = validate_execute_payload(payload)
                break
            except ValueError as exc:
                remaining = int(config.tasks.execute.conclude_timeout - (time.perf_counter() - conclude_started))
                LOG.warning(
                    "conclude fallback output invalid project=%s step=%s error=%s attempt=%s remaining=%ss",
                    pid, sid, exc, attempt, remaining,
                )
                if attempt >= config.tasks.execute.format_retries or remaining < 5:
                    return "failed"
                repair = (
                    "Your summary failed JSON/schema validation. Return one COMPLETE raw JSON object: "
                    "accepted=true, data containing description and an optional findings array. Preserve confirmed "
                    "evidence and all fields of any existing Findings; do not invent results or run new actions. "
                    "You may also call submit_fact with the same data. No prose or Markdown fences. "
                    + serialization_diagnostic(text)
                )
                checkpoint(summary_attempts=record.get("summary_attempts", 0) + 1)
                result = session.run(
                    repair, phase="execute_conclude_format", timeout=remaining, tools=True,
                    allowed_tools=allowed_tools,
                )
        if kind == "rejected":
            return "rejected"
        if data is None:
            return "failed"
        checkpoint(payload=data, status="commit_pending", commit_attempts=1)
        outcome = conclude_step(
            client, pid, sid, worker.name, data["description"],
            findings=data.get("findings"), source="execute_conclude",
            phase_ms=int((time.perf_counter() - conclude_started) * 1000),
        )
        if outcome.status in ("success", "closed"):
            return "success"
        if outcome.status == "inactive":
            return "cancelled"
        return "failed"
    finally:
        session.close()
