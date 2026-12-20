"""Private, atomic Step checkpoints for a single local dispatcher.

This journal is deliberately separate from the FGS graph: a failed serialization
is not a confirmed Fact. Never store provider credentials here. Records are
transient recovery state (not confirmed facts), kept on the dispatcher host.

States:
    running          an Execute attempt is in flight
    summary_pending  the action was interrupted; only a read-only summary may run
    commit_pending   a validated payload exists; only replay the conclude write
    needs_attention  fail closed; never auto-replay the original action
    done             the Fact (and optional Finding) was committed
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Callable


class StepRecoveryStore:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, project_id: str, step_id: str) -> Path:
        digest = hashlib.sha256(json.dumps([project_id, step_id]).encode()).hexdigest()
        return self.root / f"{digest}.json"

    def load(self, project_id: str, step_id: str) -> dict | None:
        path = self._path(project_id, step_id)
        if not path.exists():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(value, dict)
                or value.get("project_id") != project_id
                or value.get("step_id") != step_id
                or value.get("version") != 1
                or value.get("status") not in {"running", "summary_pending", "commit_pending", "needs_attention", "done"}
            ):
                raise ValueError("invalid checkpoint")
            if any(
                not isinstance(value.get(k, 0), int) or value.get(k, 0) < 0
                for k in ("summary_attempts", "commit_attempts")
            ):
                raise ValueError("invalid attempts")
            delay = value.get("retry_after", 0)
            if not isinstance(delay, (int, float)) or not math.isfinite(delay):
                raise ValueError("invalid retry timestamp")
            return value
        except (ValueError, OSError):
            # Fail closed; never turn a corrupt journal into permission to rerun.
            return {
                "status": "needs_attention",
                "reason": "checkpoint_unreadable",
                "project_id": project_id,
                "step_id": step_id,
            }

    def for_step(self, project, step) -> dict | None:
        record = self.load(project.project.id, step.id)
        instance = [project.project.created_at, step.created_at]
        if record and record.get("instance") is not None and record["instance"] != instance:
            # IDs may be reused after deleting a project. Preserve old evidence,
            # but never replay it into a newly created project with the same ID.
            os.replace(self._path(project.project.id, step.id), self.root / ("archived-" + uuid.uuid4().hex + ".json"))
            return None
        return record

    def save(self, value: dict) -> None:
        path = self._path(value["project_id"], value["step_id"])
        fd, tmp = tempfile.mkstemp(prefix=".checkpoint-", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({**value, "version": 1}, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    @staticmethod
    def ready(record: dict | None) -> bool:
        if record is None:
            return True
        return (
            record.get("status") in {"summary_pending", "commit_pending"}
            and bool(record.get("session") or record.get("payload"))
            and record.get("retry_after", 0) <= time.time()
        )

    def recover_stale_running(
        self, session_path_for: Callable[[str, str], Path]
    ) -> list[tuple[str, str, str]]:
        """Reconcile ``running`` records left behind by a dispatcher that died.

        Called once at dispatcher startup, when no task of this process is in
        flight. The original action is never replayed: if the worker's session
        file has messages, the record becomes ``summary_pending`` (read-only
        conclude fallback); otherwise it fails closed as ``needs_attention``.
        """
        changed: list[tuple[str, str, str]] = []
        for path in sorted(self.root.glob("*.json")):
            if path.name.startswith("archived-"):
                continue
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(value, dict) or value.get("status") != "running":
                continue
            project_id = value.get("project_id")
            step_id = value.get("step_id")
            if not isinstance(project_id, str) or not isinstance(step_id, str):
                continue
            session_path = session_path_for(project_id, step_id)
            session_ok = False
            try:
                session_data = json.loads(Path(session_path).read_text(encoding="utf-8"))
                session_ok = isinstance(session_data, dict) and bool(session_data.get("messages"))
            except (OSError, ValueError):
                session_ok = False
            if session_ok:
                value.update(
                    status="summary_pending",
                    session=str(session_path),
                    retry_after=0,
                    interruption_reason="dispatcher_restart",
                    last_outcome="interrupted_by_restart",
                )
            else:
                value.update(
                    status="needs_attention",
                    reason="interrupted_no_session",
                    retry_after=0,
                    last_outcome="interrupted_by_restart",
                )
            self.save(value)
            changed.append((project_id, step_id, str(value["status"])))
        return changed


def worker_identity(worker, agent_settings=None) -> str:
    """Detect incompatible worker/model changes without hashing credentials."""
    provider = getattr(agent_settings, "provider", None)
    model = getattr(agent_settings, "model", None)
    base_url = getattr(agent_settings, "base_url", None)
    identity = [worker.name, worker.type, provider, model, base_url]
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
