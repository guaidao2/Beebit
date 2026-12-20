from fastapi import APIRouter, HTTPException

from beebit.server.db import get_conn
from beebit.server.models import (
    CreateProjectRequest,
    DecideClaimRequest,
    Fact,
    Goal,
    HeartbeatRequest,
    Hint,
    ProjectDetail,
    ProjectMeta,
    ProjectSummary,
    ReopenRequest,
    ReopenResponse,
    UpdateProjectStatusRequest,
    UpdateProjectTitleRequest,
)
from beebit.server.services import (
    build_findings,
    build_goals,
    build_steps,
    check_project_active,
    check_project_completed,
    clear_project_decide,
    expire_decide_leases,
    expire_step_leases,
    get_project_or_404,
    next_fact_id,
    next_goal_id,
    next_hint_id,
    next_project_id,
    project_meta_from_row,
    utcnow,
)

router = APIRouter(tags=["projects"])


@router.get("/projects", response_model=list[ProjectSummary])
def list_projects():
    with get_conn() as conn:
        expire_step_leases(conn)
        expire_decide_leases(conn)
        rows = conn.execute("""
            SELECT p.*,
                (SELECT COUNT(*) FROM facts WHERE project_id = p.id) AS fact_count,
                (SELECT COUNT(*) FROM goals WHERE project_id = p.id) AS goal_count,
                (SELECT COUNT(*) FROM goals WHERE project_id = p.id AND status = 'active') AS active_goal_count,
                (SELECT COUNT(*) FROM steps WHERE project_id = p.id) AS step_count,
                (SELECT COUNT(*) FROM steps WHERE project_id = p.id AND concluded_at IS NULL AND abandoned = 0) AS open_step_count,
                (SELECT COUNT(*) FROM steps WHERE project_id = p.id AND concluded_at IS NULL AND abandoned = 0 AND worker IS NOT NULL) AS working_step_count,
                (SELECT COUNT(*) FROM steps WHERE project_id = p.id AND concluded_at IS NULL AND abandoned = 0 AND worker IS NULL) AS unclaimed_step_count,
                (SELECT COUNT(*) FROM findings WHERE project_id = p.id) AS finding_count,
                (SELECT COUNT(*) FROM hints WHERE project_id = p.id) AS hint_count
            FROM projects p
            ORDER BY p.created_at
        """).fetchall()
        return [
            ProjectSummary(
                id=row["id"],
                title=row["title"],
                status=row["status"],
                created_at=row["created_at"],
                decide=project_meta_from_row(row).decide,
                fact_count=row["fact_count"],
                goal_count=row["goal_count"],
                active_goal_count=row["active_goal_count"],
                step_count=row["step_count"],
                open_step_count=row["open_step_count"],
                working_step_count=row["working_step_count"],
                unclaimed_step_count=row["unclaimed_step_count"],
                finding_count=row["finding_count"],
                hint_count=row["hint_count"],
            )
            for row in rows
        ]


@router.post("/projects", response_model=ProjectDetail, status_code=201)
def create_project(body: CreateProjectRequest):
    with get_conn() as conn:
        pid = next_project_id(conn)
        now = utcnow()

        conn.execute(
            "INSERT INTO projects (id, title, status, created_at) VALUES (?, ?, 'active', ?)",
            (pid, body.title, now),
        )
        conn.execute(
            "INSERT INTO facts (id, project_id, description) VALUES (?, ?, ?)",
            ("origin", pid, body.origin),
        )
        # The initial Goal is the project's top-level completion condition.
        gid = next_goal_id(conn, pid)
        conn.execute(
            "INSERT INTO goals (id, project_id, description, parent_goal_id, status, priority, created_at) "
            "VALUES (?, ?, ?, NULL, 'active', 0, ?)",
            (gid, pid, body.goal, now),
        )

        hints = []
        if body.hints:
            for h in body.hints:
                hid = next_hint_id(conn, pid)
                conn.execute(
                    "INSERT INTO hints (id, project_id, content, creator, created_at) VALUES (?, ?, ?, ?, ?)",
                    (hid, pid, h.content, h.creator, now),
                )
                hints.append(Hint(id=hid, content=h.content, creator=h.creator, created_at=now))

        return ProjectDetail(
            project=ProjectMeta(id=pid, title=body.title, status="active", created_at=now, decide=None),
            facts=[Fact(id="origin", description=body.origin)],
            goals=[
                Goal(
                    id=gid,
                    description=body.goal,
                    parent_goal_id=None,
                    status="active",
                    priority=0,
                    created_at=now,
                )
            ],
            steps=[],
            findings=[],
            hints=hints,
        )


@router.get("/projects/{project_id}", response_model=ProjectDetail)
def get_project(project_id: str):
    with get_conn() as conn:
        expire_step_leases(conn, project_id)
        expire_decide_leases(conn, project_id)
        row = get_project_or_404(conn, project_id)

        facts = conn.execute(
            "SELECT * FROM facts WHERE project_id = ? ORDER BY rowid", (project_id,)
        ).fetchall()
        hints = conn.execute(
            "SELECT * FROM hints WHERE project_id = ? ORDER BY created_at, rowid",
            (project_id,),
        ).fetchall()

        return ProjectDetail(
            project=project_meta_from_row(row),
            facts=[Fact(**dict(f)) for f in facts],
            goals=build_goals(conn, project_id),
            steps=build_steps(conn, project_id),
            findings=build_findings(conn, project_id),
            hints=[Hint(**dict(h)) for h in hints],
        )


@router.delete("/projects/{project_id}", status_code=204)
def delete_project(project_id: str):
    with get_conn() as conn:
        get_project_or_404(conn, project_id)
        conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))


@router.put("/projects/{project_id}/title", response_model=ProjectMeta)
def update_project_title(project_id: str, body: UpdateProjectTitleRequest):
    with get_conn() as conn:
        get_project_or_404(conn, project_id)
        conn.execute(
            "UPDATE projects SET title = ? WHERE id = ?",
            (body.title, project_id),
        )
        updated = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return project_meta_from_row(updated)


@router.put("/projects/{project_id}/status", response_model=ProjectMeta)
def update_project_status(project_id: str, body: UpdateProjectStatusRequest):
    with get_conn() as conn:
        expire_decide_leases(conn, project_id)
        expire_step_leases(conn, project_id)
        row = get_project_or_404(conn, project_id)
        current_status = row["status"]
        if current_status == "completed":
            raise HTTPException(409, "Completed projects cannot change status; reopen the project instead")
        if current_status == body.status:
            return project_meta_from_row(row)

        conn.execute(
            "UPDATE projects SET status = ? WHERE id = ?",
            (body.status, project_id),
        )
        if body.status == "stopped":
            conn.execute(
                "UPDATE steps SET worker = NULL WHERE project_id = ? AND concluded_at IS NULL",
                (project_id,),
            )
            clear_project_decide(conn, project_id)
        updated = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return project_meta_from_row(updated)


@router.post("/projects/{project_id}/decide/claim", response_model=ProjectMeta)
def claim_project_decide(project_id: str, body: DecideClaimRequest):
    with get_conn() as conn:
        check_project_active(conn, project_id)
        expire_decide_leases(conn, project_id)
        row = get_project_or_404(conn, project_id)
        current_worker = row["decide_worker"]
        if current_worker is not None and current_worker != body.worker:
            raise HTTPException(409, f"Project decide is currently claimed by {current_worker}")
        if current_worker == body.worker:
            return project_meta_from_row(row)

        now = utcnow()
        conn.execute(
            """
            UPDATE projects
            SET decide_worker = ?,
                decide_trigger = ?,
                decide_started_at = ?,
                decide_last_heartbeat_at = ?
            WHERE id = ?
            """,
            (body.worker, body.trigger, now, now, project_id),
        )
        updated = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return project_meta_from_row(updated)


@router.post("/projects/{project_id}/decide/heartbeat", response_model=ProjectMeta)
def heartbeat_project_decide(project_id: str, body: HeartbeatRequest):
    with get_conn() as conn:
        check_project_active(conn, project_id)
        expire_decide_leases(conn, project_id)
        row = get_project_or_404(conn, project_id)
        current_worker = row["decide_worker"]
        if current_worker is None:
            raise HTTPException(409, "Project decide is not currently claimed")
        if current_worker != body.worker:
            raise HTTPException(409, f"Project decide is currently claimed by {current_worker}")

        now = utcnow()
        conn.execute(
            "UPDATE projects SET decide_last_heartbeat_at = ? WHERE id = ?",
            (now, project_id),
        )
        updated = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return project_meta_from_row(updated)


@router.post("/projects/{project_id}/decide/release", response_model=ProjectMeta)
def release_project_decide(project_id: str, body: HeartbeatRequest):
    with get_conn() as conn:
        check_project_active(conn, project_id)
        expire_decide_leases(conn, project_id)
        row = get_project_or_404(conn, project_id)
        current_worker = row["decide_worker"]
        if current_worker is None:
            return project_meta_from_row(row)
        if current_worker != body.worker:
            raise HTTPException(409, f"Project decide is currently claimed by {current_worker}")

        clear_project_decide(conn, project_id)
        updated = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return project_meta_from_row(updated)


@router.post("/projects/{project_id}/reopen", response_model=ReopenResponse)
def reopen_project(project_id: str, body: ReopenRequest):
    with get_conn() as conn:
        expire_decide_leases(conn, project_id)
        check_project_completed(conn, project_id)

        fid = next_fact_id(conn, project_id)
        conn.execute(
            "INSERT INTO facts (id, project_id, description) VALUES (?, ?, ?)",
            (fid, project_id, body.description),
        )
        # Re-activate every completed top-level goal.  The new fact is the
        # operator's feedback and becomes part of the confirmed world state;
        # Decide can then plan follow-up Steps or complete the goals again.
        goals = conn.execute(
            "SELECT id FROM goals WHERE project_id = ? AND parent_goal_id IS NULL AND status = 'completed'",
            (project_id,),
        ).fetchall()
        for goal in goals:
            conn.execute(
                "UPDATE goals SET status = 'active', completed_at = NULL, completion_description = NULL, "
                "completed_by = NULL WHERE id = ? AND project_id = ?",
                (goal["id"], project_id),
            )
            conn.execute(
                "DELETE FROM goal_sources WHERE goal_id = ? AND project_id = ?",
                (goal["id"], project_id),
            )
        clear_project_decide(conn, project_id)
        conn.execute(
            "UPDATE projects SET status = 'active' WHERE id = ?",
            (project_id,),
        )
        updated = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return ReopenResponse(
            project=project_meta_from_row(updated),
            fact=Fact(id=fid, description=body.description),
        )
