from __future__ import annotations

from dataclasses import dataclass

from beebit.dispatcher.runtime.cancellation import TaskCancellation


@dataclass(slots=True)
class RunningTask:
    project_id: str
    task_type: str
    worker_name: str
    cancellation: TaskCancellation
    step_id: str | None = None


@dataclass(slots=True)
class DecideCheckpoint:
    fact_count: int
    hint_count: int
    goal_count: int
    open_step_count: int
    graph_signature: tuple[object, ...] | None = None
