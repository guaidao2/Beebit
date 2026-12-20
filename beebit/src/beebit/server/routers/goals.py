from fastapi import APIRouter, Header, HTTPException, Response

from beebit.server.db import get_conn
from beebit.server.models import (
    CompleteGoalRequest,
    CreateGoalRequest,
    Goal,
    UpdateGoalRequest,
)
from beebit.server.services import (
    check_all_top_goals_completed,
    check_decide_lease_holder,
    check_project_active,
    clear_project_decide,
    get_goal_or_404,
    goal_to_model,
    next_goal_id,
    utcnow,
    validate_facts_exist,
    validate_goal_active,
)

router = APIRouter(tags=["goals"])


def _active_descendant_goal_ids(conn, project_id: str, goal_id: str) -> list[str]:
    rows = conn.execute(
        """
        WITH RECURSIVE descendants(id) AS (
            SELECT id FROM goals WHERE project_id = ? AND parent_goal_id = ?
            UNION ALL
            SELECT g.id FROM goals g JOIN descendants d ON g.parent_goal_id = d.id
            WHERE g.project_id = ?
        )
        SELECT g.id FROM descendants d JOIN goals g ON g.project_id = ? AND g.id = d.id
        WHERE g.status = 'active'
        """,
        (project_id, goal_id, project_id, project_id),
    ).fetchall()
    return [row["id"] for row in rows]


@router.post(
    "/projects/{project_id}/goals",
    response_model=Goal,
    status_code=201,
)
def create_goal(
    project_id: str,
    body: CreateGoalRequest,
    x_decide_worker: str | None = Header(default=None, alias="X-Beebit-Decide-Worker"),
):
    with get_conn() as conn:
        check_project_active(conn, project_id)
        check_decide_lease_holder(conn, project_id, x_decide_worker)
        if body.parent_goal_id is not None:
            validate_goal_active(conn, project_id, body.parent_goal_id)

        now = utcnow()
        gid = next_goal_id(conn, project_id)
        conn.execute(
            "INSERT INTO goals (id, project_id, description, parent_goal_id, status, priority, created_at, completed_at) "
            "VALUES (?, ?, ?, ?, 'active', ?, ?, NULL)",
            (gid, project_id, body.description, body.parent_goal_id, body.priority, now),
        )

        return Goal(
            id=gid,
            description=body.description,
            parent_goal_id=body.parent_goal_id,
            status="active",
            priority=body.priority,
            created_at=now,
            completed_at=None,
        )


@router.patch(
    "/projects/{project_id}/goals/{goal_id}",
    response_model=Goal,
)
def update_goal(
    project_id: str,
    goal_id: str,
    body: UpdateGoalRequest,
    x_decide_worker: str | None = Header(default=None, alias="X-Beebit-Decide-Worker"),
):
    with get_conn() as conn:
        check_project_active(conn, project_id)
        check_decide_lease_holder(conn, project_id, x_decide_worker)
        goal = get_goal_or_404(conn, project_id, goal_id)
        if goal["status"] != "active":
            raise HTTPException(409, "Only active goals can be updated")

        if body.priority is not None:
            conn.execute(
                "UPDATE goals SET priority = ? WHERE id = ? AND project_id = ?",
                (body.priority, goal_id, project_id),
            )
        if body.description is not None:
            conn.execute(
                "UPDATE goals SET description = ? WHERE id = ? AND project_id = ?",
                (body.description, goal_id, project_id),
            )

        updated = conn.execute(
            "SELECT * FROM goals WHERE id = ? AND project_id = ?",
            (goal_id, project_id),
        ).fetchone()
        return goal_to_model(conn, updated, project_id)


@router.delete("/projects/{project_id}/goals/{goal_id}", status_code=204)
def delete_sub_goal(
    project_id: str,
    goal_id: str,
    x_decide_worker: str | None = Header(default=None, alias="X-Beebit-Decide-Worker"),
):
    """Delete an active sub-goal; its Steps move to the parent goal. The root condition is immutable."""
    with get_conn() as conn:
        check_project_active(conn, project_id)
        check_decide_lease_holder(conn, project_id, x_decide_worker)
        goal = get_goal_or_404(conn, project_id, goal_id)
        if goal["parent_goal_id"] is None:
            raise HTTPException(409, "Top-level goals cannot be deleted")
        if goal["status"] != "active":
            raise HTTPException(409, "Completed goals cannot be deleted")
        child = conn.execute(
            "SELECT 1 FROM goals WHERE project_id = ? AND parent_goal_id = ? LIMIT 1",
            (project_id, goal_id),
        ).fetchone()
        if child is not None:
            raise HTTPException(409, "Goal still has sub-goals")
        # The sub-goal is gone, so its work belongs to the parent goal.
        conn.execute(
            "UPDATE steps SET goal_id = ? WHERE project_id = ? AND goal_id = ?",
            (goal["parent_goal_id"], project_id, goal_id),
        )
        conn.execute(
            "DELETE FROM goals WHERE id = ? AND project_id = ?",
            (goal_id, project_id),
        )
        return Response(status_code=204)


@router.post(
    "/projects/{project_id}/goals/{goal_id}/complete",
    response_model=Goal,
)
def complete_goal(
    project_id: str,
    goal_id: str,
    body: CompleteGoalRequest,
    x_decide_worker: str | None = Header(default=None, alias="X-Beebit-Decide-Worker"),
):
    with get_conn() as conn:
        check_project_active(conn, project_id)
        check_decide_lease_holder(conn, project_id, x_decide_worker)
        goal = get_goal_or_404(conn, project_id, goal_id)
        if goal["status"] != "active":
            raise HTTPException(409, f"Goal {goal_id} is not active ({goal['status']})")
        validate_facts_exist(conn, project_id, body.from_)

        now = utcnow()
        conn.execute(
            "UPDATE goals SET status = 'completed', completed_at = ?, completion_description = ?, completed_by = ? "
            "WHERE id = ? AND project_id = ?",
            (now, body.description, body.worker, goal_id, project_id),
        )
        for fid in body.from_:
            conn.execute(
                "INSERT OR IGNORE INTO goal_sources (goal_id, project_id, fact_id) VALUES (?, ?, ?)",
                (goal_id, project_id, fid),
            )

        # Completing a Goal ends its unfinished stages without deleting them: the still-active
        # descendants become canceled (kept as history) and their open Steps are abandoned.
        # The running workers stop on their next heartbeat, because an abandoned Step is 409.
        descendants = _active_descendant_goal_ids(conn, project_id, goal_id)
        if descendants:
            placeholders = ",".join("?" for _ in descendants)
            conn.execute(
                f"UPDATE goals SET status = 'canceled' WHERE project_id = ? AND id IN ({placeholders})",
                (project_id, *descendants),
            )
            conn.execute(
                f"UPDATE steps SET abandoned = 1, worker = NULL "
                f"WHERE project_id = ? AND concluded_at IS NULL AND goal_id IN ({placeholders})",
                (project_id, *descendants),
            )

        # The project terminates only when every current top-level completion
        # condition is met.
        if check_all_top_goals_completed(conn, project_id):
            conn.execute(
                "UPDATE projects SET status = 'completed' WHERE id = ?",
                (project_id,),
            )
            clear_project_decide(conn, project_id)
            conn.execute(
                "UPDATE steps SET worker = NULL WHERE project_id = ? AND concluded_at IS NULL",
                (project_id,),
            )

        updated = conn.execute(
            "SELECT * FROM goals WHERE id = ? AND project_id = ?",
            (goal_id, project_id),
        ).fetchone()
        return goal_to_model(conn, updated, project_id)
