from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from datetime import datetime
import yaml

from beebit.server.db import get_conn
from beebit.server.services import (
    build_findings,
    build_goals,
    build_steps,
    expire_decide_leases,
    expire_step_leases,
    get_project_or_404,
)

router = APIRouter(tags=["export"])


def format_export_timestamp(value: str | None) -> str | None:
    if not value:
        return value
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _load_project_data(conn, project_id: str):
    expire_step_leases(conn, project_id)
    expire_decide_leases(conn, project_id)
    proj = get_project_or_404(conn, project_id)
    facts = conn.execute(
        "SELECT id, description FROM facts WHERE project_id = ? ORDER BY rowid", (project_id,)
    ).fetchall()
    hints = conn.execute(
        "SELECT content, creator, created_at FROM hints WHERE project_id = ? ORDER BY created_at, rowid",
        (project_id,),
    ).fetchall()
    goals = build_goals(conn, project_id)
    steps = build_steps(conn, project_id)
    findings = build_findings(conn, project_id)
    return proj, facts, hints, goals, steps, findings


def _export_yaml(conn, project_id: str) -> str:
    proj, facts, hints, goals, steps, findings = _load_project_data(conn, project_id)
    origin_desc = next((f["description"] for f in facts if f["id"] == "origin"), "")
    top_goal = next((g for g in goals if g.parent_goal_id is None), None)

    data: dict = {
        "project": {
            "title": proj["title"],
            "status": proj["status"],
            "origin": origin_desc,
            "goal": top_goal.description if top_goal else "",
        }
    }
    if hints:
        data["hints"] = [
            {
                "content": h["content"],
                "creator": h["creator"],
                "created_at": format_export_timestamp(h["created_at"]),
            }
            for h in hints
        ]
    data["facts"] = [{"id": f["id"], "description": f["description"]} for f in facts]
    data["goals"] = [
        {
            "id": g.id,
            "description": g.description,
            "parent_goal_id": g.parent_goal_id,
            "status": g.status,
            "priority": g.priority,
            "from": list(g.from_),
            "created_at": format_export_timestamp(g.created_at),
            "completed_at": format_export_timestamp(g.completed_at),
            "completion_description": g.completion_description,
            "completed_by": g.completed_by,
        }
        for g in goals
    ]
    data["steps"] = [
        {
            "id": s.id,
            "from": list(s.from_),
            "to": s.to,
            "description": s.description,
            "goal_id": s.goal_id,
            "priority": s.priority,
            "creator": s.creator,
            "worker": s.worker,
            "abandoned": s.abandoned,
            "created_at": format_export_timestamp(s.created_at),
            "concluded_at": format_export_timestamp(s.concluded_at),
        }
        for s in steps
    ]
    if findings:
        data["findings"] = [
            {
                "id": f.id,
                "title": f.title,
                "description": f.description,
                "severity": f.severity,
                "kind": f.kind,
                "data": f.data,
                "fact_id": f.fact_id,
                "created_at": format_export_timestamp(f.created_at),
            }
            for f in findings
        ]
    return yaml.dump(data, allow_unicode=True, default_flow_style=False, sort_keys=False)


def _export_timeline(conn, project_id: str) -> str:
    proj, facts, hints, goals, steps, findings = _load_project_data(conn, project_id)
    facts_by_id = {f["id"]: f["description"] for f in facts}
    origin_desc = facts_by_id.get("origin", "")
    top_goal = next((g for g in goals if g.parent_goal_id is None), None)

    events: list[tuple[str, int, str]] = []
    order = 0

    def add(timestamp: str | None, block: str) -> None:
        nonlocal order
        events.append((timestamp or "", order, block))
        order += 1

    ts = format_export_timestamp(proj["created_at"]) or ""
    add(
        proj["created_at"],
        f"[{ts}] PROJECT CREATED\n  origin: {origin_desc}\n  goal: {top_goal.description if top_goal else ''}",
    )

    for h in hints:
        ts = format_export_timestamp(h["created_at"]) or ""
        add(h["created_at"], f"[{ts}] HINT by {h['creator']}\n  {h['content']}")

    for g in goals:
        ts = format_export_timestamp(g.created_at) or ""
        if g.parent_goal_id:
            add(g.created_at, f"[{ts}] SUB-GOAL CREATED {g.id} by {g.completed_by or 'decide'}\n  parent: {g.parent_goal_id}\n  {g.description}")
        else:
            add(g.created_at, f"[{ts}] GOAL DECLARED {g.id}\n  {g.description}")
        if g.status == "completed":
            ts = format_export_timestamp(g.completed_at) or ""
            add(
                g.completed_at,
                f"[{ts}] GOAL COMPLETED {g.id} by {g.completed_by}\n  from: {', '.join(g.from_)}\n  {g.completion_description or ''}",
            )

    for s in steps:
        ts = format_export_timestamp(s.created_at) or ""
        block = f"[{ts}] STEP DECLARED {s.id} by {s.creator}\n  from: {', '.join(s.from_)}"
        if s.goal_id:
            block += f"\n  goal: {s.goal_id}"
        block += f"\n  {s.description}"
        add(s.created_at, block)
        if s.abandoned and not s.concluded_at:
            add(s.created_at, f"[{ts}] STEP ABANDONED {s.id}")
        if s.concluded_at and s.to:
            ts = format_export_timestamp(s.concluded_at) or ""
            fact_desc = facts_by_id.get(s.to, "")
            add(
                s.concluded_at,
                f"[{ts}] STEP CONCLUDED {s.id} by {s.worker or s.creator}\n  from: {', '.join(s.from_)}\n  produced: {s.to}\n  {fact_desc}",
            )

    for f in findings:
        ts = format_export_timestamp(f.created_at) or ""
        add(
            f.created_at,
            f"[{ts}] FINDING {f.id} ({f.severity}/{f.kind})\n  {f.title}\n  fact: {f.fact_id}\n  {f.description}",
        )

    events.sort(key=lambda e: (e[0], e[1]))
    return "\n\n".join(e[2] for e in events) + "\n"


@router.get("/projects/{project_id}/export")
def export_project(project_id: str, format: str = "yaml"):
    if format not in ("yaml", "timeline"):
        raise HTTPException(400, "Supported formats: yaml, timeline")

    with get_conn() as conn:
        if format == "timeline":
            text = _export_timeline(conn, project_id)
        else:
            text = _export_yaml(conn, project_id)
        return Response(content=text, media_type="text/plain")
