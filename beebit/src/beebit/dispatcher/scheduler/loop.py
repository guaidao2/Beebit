from __future__ import annotations

import hashlib
import json
import logging
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import requests

from beebit.agent.settings import AgentSettings
from beebit.dispatcher.config import DispatchConfig, WorkerConfig
from beebit.dispatcher.models import DecideCheckpoint, RunningTask
from beebit.dispatcher.protocol.client import BeebitClient
from beebit.dispatcher.runtime.cancellation import TaskCancellation
from beebit.dispatcher.runtime.step_recovery import StepRecoveryStore, worker_identity
from beebit.dispatcher.runtime.workspace import WorkspaceManager
from beebit.dispatcher.scheduler.worker_select import choose_worker
from beebit.dispatcher.tasks.decide import run_decide_task
from beebit.dispatcher.tasks.execute import run_execute_task
from beebit.server.models import ProjectDetail, ProjectSummary, Step

LOG = logging.getLogger(__name__)
UNHEALTHY_RETRY_AFTER_SECONDS = 5
REJECTED_RETRY_AFTER_SECONDS = 5
FAILED_RETRY_BASE_SECONDS = 5
FAILED_RETRY_MAX_SECONDS = 300


@dataclass(slots=True)
class WorkerSelection:
    worker: WorkerConfig | None
    blocked_busy: list[str]
    blocked_unhealthy: list[str]
    blocked_rejected: list[str]
    blocked_failed: list[str]
    blocked_task_type: list[str]


class DispatcherLoop:
    """Scheduler: serial Decide per project, parallel Execute of Steps.

    The server is the single source of truth.  The dispatcher keeps only
    ephemeral scheduling state (local futures, Decide checkpoints, the private
    step-recovery journal).  A project-level Decide lease is a graph-mutation
    barrier: while it is held no new Execute claim is made from a stale graph.
    """

    def __init__(self, config_path: Path):
        self.config_path = config_path
        self.config = DispatchConfig.load(config_path)
        self.client = BeebitClient(self.config.server)
        self.workspace = WorkspaceManager(
            self.config.workspace_root,
            completed_action=self.config.runtime.completed_action,
        )
        namespace = hashlib.sha256(str(self.config.server).encode()).hexdigest()[:16]
        self.recovery = StepRecoveryStore(
            config_path.resolve().parent / ".runtime" / "step-recovery" / namespace
        )
        self.agent_settings: AgentSettings | None = None
        self.executor = ThreadPoolExecutor(max_workers=self.config.runtime.max_workers)
        self.cleanup_executor = ThreadPoolExecutor(max_workers=max(1, min(8, self.config.runtime.max_workers)))
        self.futures: dict[Future[str], RunningTask] = {}
        self.cleanup_futures: dict[Future[bool], tuple[str, str | None, str | None]] = {}
        self.decide_checkpoints: dict[str, DecideCheckpoint] = {}
        self.runtime_project_ids: set[str] = set()
        self.worker_unhealthy_until: dict[str, float] = {}
        self.worker_rejected_until: dict[tuple[str, str, str], float] = {}
        self.worker_failed_until: dict[tuple[str, str, str], float] = {}
        self.worker_failure_counts: dict[tuple[str, str, str], int] = {}
        self._log_state: dict[str, tuple[int, str, tuple[object, ...]]] = {}
        self._cleanup_pending: set[str] = set()
        self._inactive_cleanup_done: dict[str, str] = {}
        self.project_cursor = 0
        self._settings_checked = False
        self._startup_healthchecks_checked = False
        self._agent_settings_signature: tuple[object, ...] | None = None

    def close(self) -> None:
        if self.futures:
            LOG.info(
                "dispatcher shutting down waiting_for_tasks=%s running_projects=%s",
                len(self.futures),
                sorted({task.project_id for task in self.futures.values()}),
            )
        self.executor.shutdown(wait=True)
        self.cleanup_executor.shutdown(wait=True)
        self.workspace.close()
        self.client.close()

    def run(self, once: bool = False) -> None:
        try:
            self.run_startup_healthchecks()
            self._recover_interrupted_steps()
            while True:
                try:
                    if not self._settings_checked:
                        self._validate_server_settings()
                        self._settings_checked = True
                    self._reap_futures()
                    self._reap_cleanup_futures()
                    self._refresh_agent_settings()
                    summaries = self.client.list_projects()
                    self._initialize_decide_checkpoints(summaries)
                    self._refresh_runtime_projects(summaries)
                    self._cancel_inactive_tasks(summaries)
                    self._queue_workspace_cleanups(summaries)
                    self._dispatch_available(summaries)
                except requests.RequestException as exc:
                    if once:
                        raise
                    LOG.warning(
                        "dispatcher server request failed error=%s retry_in=%ss",
                        exc,
                        self.config.runtime.interval,
                    )
                    time.sleep(self.config.runtime.interval)
                    continue
                if once:
                    break
                time.sleep(self.config.runtime.interval)
        finally:
            self.close()

    def _recover_interrupted_steps(self) -> None:
        def session_path_for(project_id: str, step_id: str) -> Path:
            return self.workspace.session_path(project_id, "execute", f"execute-{step_id}")

        for project_id, step_id, status in self.recovery.recover_stale_running(session_path_for):
            if status == "summary_pending":
                LOG.warning(
                    "recovering interrupted step after dispatcher restart project=%s step=%s status=%s",
                    project_id, step_id, status,
                )
            else:
                LOG.error(
                    "interrupted step has no usable session; manual attention required project=%s step=%s status=%s",
                    project_id, step_id, status,
                )

    def run_startup_healthchecks_only(self) -> None:
        try:
            self.run_startup_healthchecks(show_commands=True, force=True)
        finally:
            self.close()

    # ── model settings and startup health ─────────────────────────────

    def _requires_native_worker(self) -> bool:
        return any(worker.type == "native" for worker in self.config.workers)

    def run_startup_healthchecks(self, *, show_commands: bool = False, force: bool = False) -> None:
        if self._startup_healthchecks_checked:
            return
        if not self._requires_native_worker():
            LOG.info("skip model healthcheck because configured workers are mock-only")
            self._startup_healthchecks_checked = True
            return
        try:
            settings = self.client.get_agent_settings()
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status == 403:
                message = (
                    "server rejected /settings/agent (403); the dispatcher must connect through a loopback "
                    "server URL such as http://127.0.0.1:<port>, or run on the server host"
                )
            else:
                message = f"cannot load agent model settings from server: {exc}"
            if force:
                raise RuntimeError(message) from exc
            LOG.error("%s; open the Web UI and configure the model", message)
            self._startup_healthchecks_checked = True
            return
        except Exception as exc:
            message = f"cannot load agent model settings from server: {exc}"
            if force:
                raise RuntimeError(message) from exc
            LOG.error("%s; open the Web UI and configure the model", message)
            self._startup_healthchecks_checked = True
            return
        if not settings.configured:
            self.agent_settings = None
            self._agent_settings_signature = None
            message = "agent model is not configured; open the Web UI -> Server Settings and set Base URL, Model and API Key"
            if force:
                raise RuntimeError(message)
            LOG.error(message)
            self._startup_healthchecks_checked = True
            return
        self.agent_settings = settings
        self._agent_settings_signature = self._signature(settings)
        if not force and self.config.runtime.worker_healthcheck == "disabled":
            LOG.info("skip startup model healthcheck because runtime.worker_healthcheck=disabled")
            self._startup_healthchecks_checked = True
            return
        LOG.info(
            "checking agent model provider=%s model=%s base_url=%s",
            settings.provider,
            settings.model,
            settings.base_url,
        )
        response = self.client.test_agent_settings()
        if not response.ok:
            detail = response.data.get("detail") if isinstance(response.data, dict) else response.text
            message = f"agent model healthcheck failed status={response.status_code} detail={detail}"
            if force:
                raise RuntimeError(message)
            LOG.error(message)
        else:
            LOG.info("agent model healthcheck ok model=%s", settings.model)
        self._startup_healthchecks_checked = True

    @staticmethod
    def _signature(settings: AgentSettings) -> tuple[object, ...]:
        return (
            settings.provider,
            settings.base_url,
            settings.model,
            bool(settings.api_key),
            settings.context_window,
            settings.max_tokens,
            settings.temperature,
            settings.request_timeout,
        )

    def _refresh_agent_settings(self) -> None:
        try:
            settings = self.client.get_agent_settings()
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status == 403:
                self._log_changed(
                    "dispatch/model-auth",
                    logging.ERROR,
                    "server rejected /settings/agent (403): dispatcher must use a loopback server URL "
                    "such as http://127.0.0.1:<port>, or run on the server host",
                )
                self.agent_settings = None
                self._agent_settings_signature = None
                return
            raise
        if not settings.configured:
            if self.agent_settings is not None and self._requires_native_worker():
                LOG.error("agent model configuration was cleared; dispatch is paused until it is set again")
            self.agent_settings = None
            self._agent_settings_signature = None
            return
        signature = self._signature(settings)
        if signature != self._agent_settings_signature:
            LOG.info(
                "agent model configured provider=%s model=%s base_url=%s context_window=%s",
                settings.provider,
                settings.model,
                settings.base_url,
                settings.context_window,
            )
            self.agent_settings = settings
            self._agent_settings_signature = signature

    # ── dispatch main loop ─────────────────────────────────────────────

    def _dispatch_available(self, summaries: list[ProjectSummary]) -> None:
        if self.agent_settings is None:
            if self._requires_native_worker():
                self._log_changed(
                    "dispatch/model",
                    logging.WARNING,
                    "skip dispatch because the agent model is not configured (Web UI -> Server Settings)",
                )
                return
            # Mock-only configurations do not need a model.
            self.agent_settings = AgentSettings()
        if len(self.futures) >= self.config.runtime.max_workers:
            self._log_changed(
                "dispatch/global",
                logging.INFO,
                "skip dispatch because max_workers reached running_tasks=%s",
                len(self.futures),
            )
            return
        active = [summary for summary in summaries if summary.status == "active"]
        if not active:
            self._log_changed("dispatch/global", logging.INFO, "skip dispatch because no active projects")
            return

        running_projects = self._ordered_projects(
            [summary for summary in active if summary.id in self.runtime_project_ids]
        )
        idle_projects = self._ordered_projects(
            [summary for summary in active if summary.id not in self.runtime_project_ids]
        )

        dispatched = True
        while dispatched and len(self.futures) < self.config.runtime.max_workers:
            dispatched = False
            for summary in running_projects:
                if self._try_dispatch_project(summary):
                    dispatched = True
                    if len(self.futures) >= self.config.runtime.max_workers:
                        return
            if dispatched:
                continue
            if self._running_project_count(active) >= self.config.runtime.max_running_projects:
                self._log_changed(
                    "dispatch/idle-limit",
                    logging.INFO,
                    "skip idle project dispatch because max_running_projects reached running_projects=%s",
                    self._running_project_count(active),
                )
                return
            for summary in idle_projects:
                if self._running_project_count(active) >= self.config.runtime.max_running_projects:
                    self._log_changed(
                        "dispatch/idle-limit",
                        logging.INFO,
                        "stop idle project dispatch because max_running_projects reached running_projects=%s",
                        self._running_project_count(active),
                    )
                    return
                if self._try_dispatch_project(summary):
                    dispatched = True
                    break

    def _ordered_projects(self, summaries: list[ProjectSummary]) -> list[ProjectSummary]:
        if not summaries:
            return []
        ids = [summary.id for summary in summaries]
        ids.sort()
        offset = self.project_cursor % len(ids)
        ordered_ids = ids[offset:] + ids[:offset]
        by_id = {summary.id: summary for summary in summaries}
        self.project_cursor += 1
        return [by_id[project_id] for project_id in ordered_ids]

    def _try_dispatch_project(self, summary: ProjectSummary) -> bool:
        skip_scope = f"project:{summary.id}:skip"
        container_name = self.workspace.container_name(summary.id)
        if container_name in self._cleanup_pending:
            self._log_changed(
                f"{skip_scope}:cleanup_pending",
                logging.DEBUG,
                "skip project=%s because workspace cleanup is still pending path=%s",
                summary.id, container_name,
            )
            return False
        if self._project_running_task_count(summary.id) >= self.config.runtime.max_project_workers:
            self._log_changed(
                f"{skip_scope}:max_project_workers",
                logging.DEBUG,
                "skip project=%s because max_project_workers reached running_tasks=%s",
                summary.id, self._project_running_task_summary(summary.id),
            )
            return False

        project = self.client.get_project(summary.id)
        if project.project.status != "active":
            return False

        # A brand-new project: Decide plans the first Steps.
        if self._is_initial_project(project):
            if self._project_has_running_decide(project.project.id):
                return False
            return self._dispatch_decide(project, "initial")

        # The graph changed since the last Decide run (facts, hints, goals,
        # steps or findings): decide again from a clean context.
        if project.project.decide is None:
            decide_trigger = self._decide_trigger(project)
            if decide_trigger is not None:
                return self._dispatch_decide(project, decide_trigger)

        # A Decide lease is a graph-mutation barrier: do not start new Execute
        # claims from the snapshot while Decide is still evaluating it.
        if project.project.decide is not None:
            self._log_changed(
                f"{skip_scope}:decide_claimed",
                logging.DEBUG,
                "skip execute project=%s because decide is claimed by %s",
                summary.id, project.project.decide.worker,
            )
            return False

        # Unclaimed open Steps → Execute, highest priority first.
        running_step_ids = self._project_running_execute_steps(summary.id)
        unclaimed_steps = [
            step
            for step in project.steps
            if step.to is None
            and step.concluded_at is None
            and step.worker is None
            and not step.abandoned
            and step.id not in running_step_ids
        ]
        if unclaimed_steps:
            unclaimed_steps.sort(key=lambda step: (-step.priority, step.created_at, step.id))
            for step in unclaimed_steps:
                if not self._step_ready(project, step):
                    continue
                if self._dispatch_execute(project, step):
                    return True
        return False

    # ── Decide ─────────────────────────────────────────────────────────

    def _dispatch_decide(self, project: ProjectDetail, trigger: str) -> bool:
        selection = self._select_worker(project.project.id, "decide")
        worker = selection.worker
        if worker is None:
            self._log_changed(
                f"project:{project.project.id}:worker:decide",
                logging.INFO,
                "no worker available for decide project=%s blocked_busy=%s blocked_unhealthy=%s blocked_rejected=%s blocked_failed=%s",
                project.project.id, selection.blocked_busy, selection.blocked_unhealthy,
                selection.blocked_rejected, selection.blocked_failed,
            )
            return False
        self._clear_log_state(f"project:{project.project.id}:worker:decide")
        claim = self.client.claim_decide(project.project.id, worker.name, trigger)
        if claim.status_code in (403, 409):
            level = logging.INFO if claim.status_code == 403 else logging.WARNING
            LOG.log(
                level,
                "decide claim failed project=%s worker=%s status=%s",
                project.project.id, worker.name, claim.status_code,
            )
            return False
        if not claim.ok:
            LOG.warning("decide claim failed project=%s worker=%s status=%s", project.project.id, worker.name, claim.status_code)
            return False
        try:
            future = self.executor.submit(
                run_decide_task,
                self.config,
                self.client,
                self.workspace,
                self.agent_settings,
                project,
                worker,
                cancellation := TaskCancellation(),
            )
        except Exception:
            LOG.exception("failed to submit decide task project=%s worker=%s", project.project.id, worker.name)
            self._best_effort_release_decide(project.project.id, worker.name)
            return False
        self.futures[future] = RunningTask(project.project.id, "decide", worker.name, cancellation)
        self.runtime_project_ids.add(project.project.id)
        self._clear_project_log_state(project.project.id)
        LOG.info("dispatched decide project=%s worker=%s trigger=%s", project.project.id, worker.name, trigger)
        return True

    def _project_has_running_decide(self, project_id: str) -> bool:
        return any(
            task.project_id == project_id and task.task_type == "decide"
            for task in self.futures.values()
        )

    def _decide_trigger(self, project: ProjectDetail) -> str | None:
        open_step_count = self._project_open_step_count(project)
        checkpoint = self.decide_checkpoints.get(project.project.id)
        if checkpoint is None:
            return "initial"
        changes: list[str] = []
        if len(project.facts) > checkpoint.fact_count:
            changes.append(f"facts:{checkpoint.fact_count}->{len(project.facts)}")
        if len(project.hints) > checkpoint.hint_count:
            changes.append(f"hints:{checkpoint.hint_count}->{len(project.hints)}")
        if len(project.goals) > checkpoint.goal_count:
            changes.append(f"goals:{checkpoint.goal_count}->{len(project.goals)}")
        if checkpoint.open_step_count > 0 and open_step_count == 0:
            changes.append(f"open_steps:{checkpoint.open_step_count}->0")
        signature = self._graph_signature(project)
        if checkpoint.graph_signature is not None and signature != checkpoint.graph_signature:
            changes.append("graph_state")
        if not changes:
            return None
        return ",".join(changes)

    @staticmethod
    def _graph_signature(project: ProjectDetail) -> tuple[object, ...]:
        """Graph changes excluding ephemeral Worker claims and heartbeats."""
        goals = tuple(sorted(
            (
                goal.id,
                goal.description,
                goal.parent_goal_id or "",
                goal.status,
                goal.priority,
                tuple(goal.from_),
                goal.completion_description or "",
            )
            for goal in project.goals
        ))
        steps = tuple(sorted(
            (
                step.id,
                tuple(step.from_),
                step.to or "",
                step.description,
                step.goal_id or "",
                step.priority,
                step.abandoned,
                step.creator,
            )
            for step in project.steps
        ))
        facts = tuple(sorted((fact.id, fact.description) for fact in project.facts))
        hints = tuple(sorted((hint.id, hint.content) for hint in project.hints))
        findings = tuple(sorted(
            (
                finding.id,
                finding.title,
                finding.description,
                finding.severity,
                finding.kind,
                finding.fact_id or "",
                json.dumps(finding.data, sort_keys=True, ensure_ascii=False),
            )
            for finding in project.findings
        ))
        return facts, goals, steps, hints, findings

    # ── Execute ────────────────────────────────────────────────────────

    def _dispatch_execute(self, project: ProjectDetail, step: Step) -> bool:
        store = self.recovery
        record = store.for_step(project, step)
        if not self._step_ready(project, step):
            return False
        preferred = record.get("worker") if record else None
        selection = self._select_worker(project.project.id, "execute", preferred_worker=preferred)
        worker = selection.worker
        if worker is None:
            self._log_changed(
                f"project:{project.project.id}:worker:execute",
                logging.INFO,
                "no worker available for execute project=%s step=%s blocked_busy=%s blocked_unhealthy=%s blocked_rejected=%s blocked_failed=%s",
                project.project.id, step.id, selection.blocked_busy, selection.blocked_unhealthy,
                selection.blocked_rejected, selection.blocked_failed,
            )
            return False
        if record and record.get("worker_identity") not in (None, worker_identity(worker, self.agent_settings)):
            record.update(
                status="needs_attention",
                reason="worker_identity_changed",
                retry_after=0,
                last_outcome="identity_changed",
            )
            store.save(record)
            LOG.error(
                "step recovery needs attention: worker/model identity changed project=%s step=%s",
                project.project.id, step.id,
            )
            return False
        self._clear_log_state(f"project:{project.project.id}:worker:execute")
        claim = self.client.step_heartbeat(project.project.id, step.id, worker.name)
        if claim.status_code in (403, 409):
            LOG.info(
                "execute claim failed project=%s step=%s worker=%s status=%s",
                project.project.id, step.id, worker.name, claim.status_code,
            )
            return False
        if not claim.ok:
            LOG.warning(
                "execute claim failed project=%s step=%s worker=%s status=%s",
                project.project.id, step.id, worker.name, claim.status_code,
            )
            return False
        try:
            future = self.executor.submit(
                run_execute_task,
                self.config,
                self.client,
                self.workspace,
                self.agent_settings,
                project,
                step,
                worker,
                cancellation := TaskCancellation(),
                store,
            )
        except Exception:
            LOG.exception("failed to submit execute task project=%s step=%s worker=%s", project.project.id, step.id, worker.name)
            self._best_effort_release(project.project.id, step.id, worker.name)
            return False
        self.futures[future] = RunningTask(
            project.project.id, "execute", worker.name, cancellation, step_id=step.id,
        )
        self.runtime_project_ids.add(project.project.id)
        self._clear_project_log_state(project.project.id)
        LOG.info("dispatched execute project=%s step=%s worker=%s", project.project.id, step.id, worker.name)
        return True

    def _step_ready(self, project: ProjectDetail, step: Step) -> bool:
        store = self.recovery
        record = store.for_step(project, step)
        ready = store.ready(record)
        if record and not ready and record.get("status") in {"needs_attention", "running"}:
            self._log_changed(
                f"recovery:{project.project.id}:{step.id}",
                logging.ERROR,
                "step requires manual attention, automatic replay is forbidden project=%s step=%s status=%s",
                project.project.id, step.id, record.get("status"),
            )
        if record and ready and not any(w.name == record.get("worker") for w in self.config.workers):
            self._log_changed(
                f"recovery:{project.project.id}:{step.id}",
                logging.ERROR,
                "step recovery is missing its original worker project=%s step=%s",
                project.project.id, step.id,
            )
            return False
        return ready

    def _project_running_execute_steps(self, project_id: str) -> set[str]:
        return {
            task.step_id
            for task in self.futures.values()
            if task.project_id == project_id and task.task_type == "execute" and task.step_id is not None
        }

    # ── worker selection ───────────────────────────────────────────────

    def _select_worker(
        self, project_id: str, task_type: str, *, preferred_worker: str | None = None
    ) -> WorkerSelection:
        now = time.time()
        candidates: list[WorkerConfig] = []
        blocked_busy: list[str] = []
        blocked_unhealthy: list[str] = []
        blocked_rejected: list[str] = []
        blocked_failed: list[str] = []
        blocked_task_type: list[str] = []
        running_counts = self._worker_counts()
        for worker in self.config.workers:
            if preferred_worker is not None and worker.name != preferred_worker:
                continue
            if task_type not in worker.task_types:
                blocked_task_type.append(worker.name)
                continue
            running = running_counts.get(worker.name, 0)
            if running >= worker.max_running:
                blocked_busy.append(f"{worker.name}({running}/{worker.max_running})")
                continue
            unhealthy_until = self.worker_unhealthy_until.get(worker.name, 0)
            if unhealthy_until > now:
                blocked_unhealthy.append(f"{worker.name}({unhealthy_until - now:.1f}s)")
                continue
            rejected_until = self.worker_rejected_until.get((project_id, task_type, worker.name), 0)
            if rejected_until > now:
                blocked_rejected.append(f"{worker.name}({rejected_until - now:.1f}s)")
                continue
            failed_until = self.worker_failed_until.get((project_id, task_type, worker.name), 0)
            if failed_until > now:
                blocked_failed.append(f"{worker.name}({failed_until - now:.1f}s)")
                continue
            candidates.append(worker)
        if not candidates:
            LOG.debug(
                "worker selection project=%s task=%s no candidates blocked_busy=%s blocked_unhealthy=%s blocked_rejected=%s blocked_failed=%s blocked_task_type=%s",
                project_id, task_type, blocked_busy, blocked_unhealthy, blocked_rejected, blocked_failed, blocked_task_type,
            )
            return WorkerSelection(
                worker=None,
                blocked_busy=blocked_busy,
                blocked_unhealthy=blocked_unhealthy,
                blocked_rejected=blocked_rejected,
                blocked_failed=blocked_failed,
                blocked_task_type=blocked_task_type,
            )
        ordered = choose_worker(candidates, running_counts)
        LOG.debug(
            "worker selection project=%s task=%s candidates=%s blocked_busy=%s blocked_unhealthy=%s blocked_rejected=%s blocked_failed=%s chosen=%s",
            project_id, task_type,
            [f"{worker.name}({running_counts.get(worker.name, 0)}/{worker.max_running},p{worker.priority})" for worker in candidates],
            blocked_busy, blocked_unhealthy, blocked_rejected, blocked_failed,
            ordered[0].name if ordered else None,
        )
        return WorkerSelection(
            worker=ordered[0] if ordered else None,
            blocked_busy=blocked_busy,
            blocked_unhealthy=blocked_unhealthy,
            blocked_rejected=blocked_rejected,
            blocked_failed=blocked_failed,
            blocked_task_type=blocked_task_type,
        )

    def _worker_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for task in self.futures.values():
            counts[task.worker_name] = counts.get(task.worker_name, 0) + 1
        return counts

    # ── project state helpers ──────────────────────────────────────────

    def _project_running_task_count(self, project_id: str) -> int:
        return sum(1 for task in self.futures.values() if task.project_id == project_id)

    def _project_running_task_summary(self, project_id: str) -> list[str]:
        summary: list[str] = []
        for task in self.futures.values():
            if task.project_id != project_id:
                continue
            if task.step_id is None:
                summary.append(f"{task.task_type}:{task.worker_name}")
            else:
                summary.append(f"{task.task_type}:{task.worker_name}:{task.step_id}")
        summary.sort()
        return summary

    def _running_project_count(self, summaries: list[ProjectSummary]) -> int:
        active_ids = {summary.id for summary in summaries if summary.status == "active"}
        return len(self.runtime_project_ids & active_ids)

    def _project_open_step_count(self, project: ProjectDetail) -> int:
        return sum(
            1
            for step in project.steps
            if step.to is None and step.concluded_at is None and not step.abandoned
        )

    def _is_initial_project(self, project: ProjectDetail) -> bool:
        fact_ids = {fact.id for fact in project.facts}
        if fact_ids != {"origin"} or len(project.facts) != 1:
            return False
        if not project.goals:
            return False
        return not project.steps

    # ── future reaping ─────────────────────────────────────────────────

    def _reap_futures(self) -> None:
        done = [future for future in self.futures if future.done()]
        for future in done:
            task = self.futures.pop(future)
            try:
                outcome = future.result()
                if outcome == "cancelled":
                    LOG.info("task cancelled project=%s task=%s worker=%s", task.project_id, task.task_type, task.worker_name)
                elif outcome not in ("success", "continue"):
                    LOG.warning(
                        "task finished project=%s task=%s worker=%s outcome=%s",
                        task.project_id, task.task_type, task.worker_name, outcome,
                    )
                self._clear_project_log_state(task.project_id)
                if outcome == "unhealthy":
                    self.worker_unhealthy_until[task.worker_name] = time.time() + UNHEALTHY_RETRY_AFTER_SECONDS
                else:
                    self.worker_unhealthy_until.pop(task.worker_name, None)
                rejection_key = (task.project_id, task.task_type, task.worker_name)
                if outcome == "rejected":
                    self.worker_rejected_until[rejection_key] = time.time() + REJECTED_RETRY_AFTER_SECONDS
                else:
                    self.worker_rejected_until.pop(rejection_key, None)
                failure_key = (task.project_id, task.task_type, task.worker_name)
                if outcome == "failed":
                    failures = self.worker_failure_counts.get(failure_key, 0) + 1
                    delay = min(FAILED_RETRY_MAX_SECONDS, FAILED_RETRY_BASE_SECONDS * (2 ** (failures - 1)))
                    self.worker_failure_counts[failure_key] = failures
                    self.worker_failed_until[failure_key] = time.time() + delay
                    LOG.warning(
                        "task failed, backing off project=%s task=%s worker=%s consecutive=%s retry_in=%ss",
                        task.project_id, task.task_type, task.worker_name, failures, delay,
                    )
                else:
                    self.worker_failure_counts.pop(failure_key, None)
                    self.worker_failed_until.pop(failure_key, None)
                if task.task_type == "decide" and outcome == "continue":
                    self.decide_checkpoints.pop(task.project_id, None)
                elif task.task_type == "decide" and outcome == "success":
                    current = self.client.get_project(task.project_id)
                    if current.project.status == "active":
                        self.decide_checkpoints[task.project_id] = DecideCheckpoint(
                            fact_count=len(current.facts),
                            hint_count=len(current.hints),
                            goal_count=len(current.goals),
                            open_step_count=self._project_open_step_count(current),
                            graph_signature=self._graph_signature(current),
                        )
            except Exception:
                LOG.exception("task crashed project=%s task=%s worker=%s", task.project_id, task.task_type, task.worker_name)
                failure_key = (task.project_id, task.task_type, task.worker_name)
                failures = self.worker_failure_counts.get(failure_key, 0) + 1
                delay = min(FAILED_RETRY_MAX_SECONDS, FAILED_RETRY_BASE_SECONDS * (2 ** (failures - 1)))
                self.worker_failure_counts[failure_key] = failures
                self.worker_failed_until[failure_key] = time.time() + delay

    # ── workspace cleanup ──────────────────────────────────────────────

    def _cleanup_completed_workspaces(self, summaries: list[ProjectSummary]) -> None:
        for summary in summaries:
            if summary.status != "completed":
                continue
            if self._project_running_task_count(summary.id) > 0:
                # Let cancelled Execute processes finish writing their session
                # before the completed workspace is removed.
                continue
            if self._inactive_cleanup_done.get(summary.id) == summary.status:
                continue
            workspace_name = self.workspace.container_name(summary.id)
            if workspace_name in self._cleanup_pending:
                continue
            if not self.workspace.needs_completed_cleanup(summary.id):
                self._inactive_cleanup_done[summary.id] = summary.status
                continue
            future = self.cleanup_executor.submit(self.workspace.cleanup_completed, summary.id)
            self.cleanup_futures[future] = (workspace_name, summary.id, summary.status)
            self._cleanup_pending.add(workspace_name)

    def _cleanup_stopped_workspaces(self, summaries: list[ProjectSummary]) -> None:
        for summary in summaries:
            if summary.status != "stopped":
                continue
            if self._inactive_cleanup_done.get(summary.id) == summary.status:
                continue
            workspace_name = self.workspace.container_name(summary.id)
            if workspace_name in self._cleanup_pending:
                continue
            if not self.workspace.needs_stopped_cleanup(summary.id):
                self._inactive_cleanup_done[summary.id] = summary.status
                continue
            future = self.cleanup_executor.submit(self.workspace.cleanup_stopped, summary.id)
            self.cleanup_futures[future] = (workspace_name, summary.id, summary.status)
            self._cleanup_pending.add(workspace_name)

    def _queue_workspace_cleanups(self, summaries: list[ProjectSummary]) -> None:
        self._cleanup_completed_workspaces(summaries)
        self._cleanup_stopped_workspaces(summaries)

    def _reap_cleanup_futures(self) -> None:
        done = [future for future in self.cleanup_futures if future.done()]
        for future in done:
            name, project_id, target_status = self.cleanup_futures.pop(future)
            self._cleanup_pending.discard(name)
            try:
                success = future.result()
                if success and project_id is not None and target_status in ("completed", "stopped"):
                    self._inactive_cleanup_done[project_id] = target_status
                elif project_id is not None:
                    self._inactive_cleanup_done.pop(project_id, None)
            except Exception:
                if project_id is not None:
                    self._inactive_cleanup_done.pop(project_id, None)
                LOG.exception("workspace cleanup failed path=%s", name)

    def _refresh_runtime_projects(self, summaries: list[ProjectSummary]) -> None:
        active_ids = {summary.id for summary in summaries if summary.status == "active"}
        self.runtime_project_ids.intersection_update(active_ids)
        inactive_status_by_id = {summary.id: summary.status for summary in summaries if summary.status != "active"}
        for project_id, status in list(self._inactive_cleanup_done.items()):
            current_status = inactive_status_by_id.get(project_id)
            if current_status != status:
                self._inactive_cleanup_done.pop(project_id, None)
        # A stopped/completed project loses its in-memory Decide checkpoint, so
        # resuming or reopening it always starts Decide from a fresh evaluation.
        for project_id in list(self.decide_checkpoints):
            if project_id not in active_ids:
                self.decide_checkpoints.pop(project_id, None)

    def _cancel_inactive_tasks(self, summaries: list[ProjectSummary]) -> None:
        status_by_project = {summary.id: summary.status for summary in summaries}
        for task in self.futures.values():
            status = status_by_project.get(task.project_id, "deleted")
            if status != "active" and task.cancellation.cancel(status):
                LOG.info(
                    "cancelling running task for inactive project project=%s task=%s worker=%s status=%s",
                    task.project_id, task.task_type, task.worker_name, status,
                )

    def _initialize_decide_checkpoints(self, summaries: list[ProjectSummary]) -> None:
        for summary in summaries:
            if summary.status != "active":
                continue
            if summary.id in self.decide_checkpoints:
                continue
            if summary.open_step_count == 0:
                continue
            self.decide_checkpoints[summary.id] = DecideCheckpoint(
                fact_count=summary.fact_count,
                hint_count=summary.hint_count,
                goal_count=summary.goal_count,
                open_step_count=summary.open_step_count,
            )

    # ── release helpers ────────────────────────────────────────────────

    def _best_effort_release(self, project_id: str, step_id: str, worker_name: str) -> None:
        response = self.client.release_step(project_id, step_id, worker_name)
        if not response.ok and response.status_code not in (403, 409):
            LOG.warning("step release failed project=%s step=%s worker=%s status=%s", project_id, step_id, worker_name, response.status_code)

    def _best_effort_release_decide(self, project_id: str, worker_name: str) -> None:
        response = self.client.release_decide(project_id, worker_name)
        if not response.ok and response.status_code not in (403, 409):
            LOG.warning("decide release failed project=%s worker=%s status=%s", project_id, worker_name, response.status_code)

    # ── log state helpers ──────────────────────────────────────────────

    def _log_changed(self, scope: str, level: int, message: str, *args: object) -> None:
        state = (level, message, args)
        if self._log_state.get(scope) == state:
            return
        self._log_state[scope] = state
        LOG.log(level, message, *args)

    def _clear_log_state(self, scope: str) -> None:
        self._log_state.pop(scope, None)

    def _clear_project_log_state(self, project_id: str) -> None:
        prefix = f"project:{project_id}:"
        for scope in list(self._log_state):
            if scope.startswith(prefix):
                self._log_state.pop(scope, None)

    def _validate_server_settings(self) -> None:
        settings = self.client.get_settings()
        interval = self.config.runtime.interval
        for name, value in (("step_timeout", settings.step_timeout), ("decide_timeout", settings.decide_timeout)):
            if value <= interval:
                raise RuntimeError(
                    f"server {name}={value}s must be greater than dispatcher interval={interval}s"
                )
            if value < interval * 2:
                LOG.warning(
                    "server %s is tight %s=%ss interval=%ss; heartbeat slack is only %ss",
                    name, name, value, interval, value - interval,
                )
                continue
            LOG.info("server setting validated %s=%ss interval=%ss", name, value, interval)
