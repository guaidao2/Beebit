"""Structured, read-only FGS graph queries for Beebit's built-in agent.

The dispatcher writes a small JSON snapshot into ``.beebit/graph.json``; the
``graph`` tool answers bounded queries against that snapshot.  Both Decide and
Execute see the graph through this one schema (Fact / Goal / Step / Finding /
Hint), which is the only shared external memory between activities.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

GRAPH_RELATIVE_PATH = ".beebit/graph.json"
DEFAULT_LIMIT = 20
MAX_LIMIT = 50
MAX_NODE_TEXT = 8000
MAX_SUMMARY_TEXT = 1200
MAX_OVERVIEW_FACTS = 8
MAX_OVERVIEW_HINTS = 5
MAX_OVERVIEW_FINDINGS = 5


def write_snapshot(workspace: Path, snapshot: dict[str, Any]) -> Path:
    path = Path(workspace) / GRAPH_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return path


def load_snapshot(workspace: Path) -> dict[str, Any]:
    path = Path(workspace) / GRAPH_RELATIVE_PATH
    if not path.is_file():
        raise ValueError(f"graph snapshot not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read graph snapshot: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("graph snapshot must be a JSON object")
    return data


def _clip(value: Any, limit: int = MAX_SUMMARY_TEXT) -> str:
    text = str(value or "")
    if len(text) <= limit:
        return text
    return text[:limit] + "…[truncated]"


def _items(snapshot: dict[str, Any], key: str) -> list[dict[str, Any]]:
    return [item for item in snapshot.get(key) or [] if isinstance(item, dict)]


def _index(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for item in items:
        item_id = str(item.get("id") or "")
        if item_id:
            result[item_id] = item
    return result


def _fact_summary(fact: dict[str, Any], limit: int = 500) -> dict[str, Any]:
    return {"type": "fact", "id": str(fact.get("id") or ""), "description": _clip(fact.get("description"), limit)}


def _goal_summary(goal: dict[str, Any], limit: int = 800) -> dict[str, Any]:
    return {
        "type": "goal",
        "id": str(goal.get("id") or ""),
        "description": _clip(goal.get("description"), limit),
        "parent_goal_id": goal.get("parent_goal_id"),
        "status": goal.get("status"),
        "priority": goal.get("priority", 0),
        "from": [str(v) for v in goal.get("from") or []],
    }


def _step_summary(step: dict[str, Any], limit: int = 800) -> dict[str, Any]:
    return {
        "type": "step",
        "id": str(step.get("id") or ""),
        "from": [str(v) for v in step.get("from") or []],
        "to": step.get("to"),
        "goal_id": step.get("goal_id"),
        "priority": step.get("priority", 0),
        "worker": step.get("worker"),
        "abandoned": bool(step.get("abandoned")),
        "description": _clip(step.get("description"), limit),
    }


def _finding_summary(finding: dict[str, Any], limit: int = 500) -> dict[str, Any]:
    return {
        "type": "finding",
        "id": str(finding.get("id") or ""),
        "title": _clip(finding.get("title"), limit),
        "severity": finding.get("severity"),
        "kind": finding.get("kind"),
        "fact_id": finding.get("fact_id"),
        "description": _clip(finding.get("description"), limit),
    }


def _hint_summary(hint: dict[str, Any], limit: int = 500) -> dict[str, Any]:
    return {"type": "hint", "id": str(hint.get("id") or ""), "content": _clip(hint.get("content"), limit)}


def _limit(value: Any, default: int = DEFAULT_LIMIT) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(MAX_LIMIT, parsed))


def _snippet(text: Any, needle: str, limit: int = 400) -> str:
    source = str(text or "")
    position = source.lower().find(needle)
    if position < 0:
        return _clip(source, limit)
    start = max(0, position - limit // 3)
    end = min(len(source), start + limit)
    prefix = "…" if start else ""
    suffix = "…" if end < len(source) else ""
    return prefix + source[start:end] + suffix


def _is_open_step(step: dict[str, Any]) -> bool:
    return not step.get("to") and not step.get("concluded_at") and not step.get("abandoned")


def _overview(snapshot: dict[str, Any], limit: int) -> dict[str, Any]:
    facts = _items(snapshot, "facts")
    goals = _items(snapshot, "goals")
    steps = _items(snapshot, "steps")
    findings = _items(snapshot, "findings")
    hints = _items(snapshot, "hints")
    fact_index = _index(facts)
    open_steps = [step for step in steps if _is_open_step(step)]
    origin = fact_index.get("origin")
    seen_facts = [fact for fact in facts if str(fact.get("id") or "") != "origin"]
    return {
        "query": "overview",
        "project": snapshot.get("project") or {},
        "counts": {
            "facts": len(facts),
            "goals": len(goals),
            "active_goals": sum(1 for goal in goals if goal.get("status") == "active"),
            "completed_goals": sum(1 for goal in goals if goal.get("status") == "completed"),
            "steps": len(steps),
            "open_steps": len(open_steps),
            "findings": len(findings),
            "hints": len(hints),
        },
        "origin": _clip(origin.get("description"), MAX_SUMMARY_TEXT) if origin else None,
        "goals": [_goal_summary(goal, 600) for goal in goals[:limit]],
        "goals_truncated": len(goals) > limit,
        "open_steps": [_step_summary(step) for step in open_steps[:limit]],
        "open_steps_truncated": len(open_steps) > limit,
        "recent_facts": [_fact_summary(fact, 500) for fact in seen_facts[-MAX_OVERVIEW_FACTS:]],
        "recent_facts_truncated": len(seen_facts) > MAX_OVERVIEW_FACTS,
        "findings": [_finding_summary(finding) for finding in findings[-MAX_OVERVIEW_FINDINGS:]],
        "findings_truncated": len(findings) > MAX_OVERVIEW_FINDINGS,
        "hints": [_hint_summary(hint) for hint in hints[-MAX_OVERVIEW_HINTS:]],
        "hints_truncated": len(hints) > MAX_OVERVIEW_HINTS,
        "hint": (
            "Call graph(query=\"frontier\") for all open Steps, graph(query=\"get\", id=...) for full node text, "
            "graph(query=\"search\", text=...) or graph(query=\"neighbors\", id=...) for relationships."
        ),
    }


def _frontier(snapshot: dict[str, Any], limit: int) -> dict[str, Any]:
    steps = [step for step in _items(snapshot, "steps") if _is_open_step(step)]
    return {
        "query": "frontier",
        "count": len(steps),
        "truncated": len(steps) > limit,
        "open_steps": [_step_summary(step, 2000) for step in steps[:limit]],
    }


def _get(snapshot: dict[str, Any], node_id: str | None, limit: int) -> dict[str, Any]:
    if not node_id:
        raise ValueError("id is required for graph(query=\"get\")")
    facts = _index(_items(snapshot, "facts"))
    goals = _index(_items(snapshot, "goals"))
    steps = _index(_items(snapshot, "steps"))
    findings = _index(_items(snapshot, "findings"))
    hints = _index(_items(snapshot, "hints"))
    if node_id in facts:
        fact = facts[node_id]
        outgoing = [_step_summary(s, 300) for s in steps.values() if node_id in [str(v) for v in s.get("from") or []]]
        incoming = [_step_summary(s, 300) for s in steps.values() if str(s.get("to") or "") == node_id]
        linked = [_finding_summary(f, 300) for f in findings.values() if str(f.get("fact_id") or "") == node_id]
        completed_for = [_goal_summary(g, 300) for g in goals.values() if node_id in [str(v) for v in g.get("from") or []]]
        return {
            "query": "get",
            "type": "fact",
            "id": node_id,
            "description": _clip(fact.get("description"), MAX_NODE_TEXT),
            "outgoing_steps": outgoing[:limit],
            "incoming_steps": incoming[:limit],
            "findings": linked[:limit],
            "goals_completed_with_this_fact": completed_for[:limit],
            "truncated": any(len(x) > limit for x in (outgoing, incoming, linked, completed_for)),
        }
    if node_id in goals:
        goal = goals[node_id]
        source_facts = [_fact_summary(facts[v], 500) for v in goal.get("from") or [] if v in facts]
        linked_steps = [_step_summary(s, 500) for s in steps.values() if s.get("goal_id") == node_id]
        children = [_goal_summary(g, 300) for g in goals.values() if g.get("parent_goal_id") == node_id]
        return {
            "query": "get",
            "type": "goal",
            "id": node_id,
            "description": _clip(goal.get("description"), MAX_NODE_TEXT),
            "parent_goal_id": goal.get("parent_goal_id"),
            "status": goal.get("status"),
            "priority": goal.get("priority", 0),
            "completion_description": goal.get("completion_description"),
            "source_facts": source_facts[:limit],
            "steps": linked_steps[:limit],
            "child_goals": children[:limit],
            "truncated": any(len(x) > limit for x in (source_facts, linked_steps, children)),
        }
    if node_id in steps:
        step = steps[node_id]
        source_facts = [_fact_summary(facts[v], 500) for v in step.get("from") or [] if v in facts]
        target = facts.get(str(step.get("to") or ""))
        goal = goals.get(str(step.get("goal_id") or ""))
        return {
            "query": "get",
            "type": "step",
            "id": node_id,
            "from": [str(v) for v in step.get("from") or []],
            "to": step.get("to"),
            "goal_id": step.get("goal_id"),
            "priority": step.get("priority", 0),
            "worker": step.get("worker"),
            "abandoned": bool(step.get("abandoned")),
            "description": _clip(step.get("description"), MAX_NODE_TEXT),
            "source_facts": source_facts[:limit],
            "target_fact": _fact_summary(target, 2000) if target else None,
            "goal": _goal_summary(goal, 500) if goal else None,
        }
    if node_id in findings:
        finding = findings[node_id]
        fact = facts.get(str(finding.get("fact_id") or ""))
        return {
            "query": "get",
            "type": "finding",
            "id": node_id,
            "title": finding.get("title"),
            "description": _clip(finding.get("description"), MAX_NODE_TEXT),
            "severity": finding.get("severity"),
            "kind": finding.get("kind"),
            "data": finding.get("data"),
            "fact": _fact_summary(fact, 2000) if fact else None,
        }
    if node_id in hints:
        hint = hints[node_id]
        return {
            "query": "get",
            "type": "hint",
            "id": node_id,
            "content": _clip(hint.get("content"), MAX_NODE_TEXT),
            "creator": hint.get("creator"),
            "created_at": hint.get("created_at"),
        }
    raise ValueError(f"unknown graph node: {node_id}")


def _search(snapshot: dict[str, Any], text: str | None, limit: int) -> dict[str, Any]:
    needle = str(text or "").strip().lower()
    if not needle:
        raise ValueError("text is required for graph(query=\"search\")")
    results: list[dict[str, Any]] = []
    for fact in _items(snapshot, "facts"):
        haystack = f"{fact.get('id') or ''} {fact.get('description') or ''}".lower()
        if needle in haystack:
            results.append({"type": "fact", "id": fact.get("id"), "snippet": _snippet(fact.get("description"), needle)})
    for goal in _items(snapshot, "goals"):
        haystack = f"{goal.get('id') or ''} {goal.get('description') or ''}".lower()
        if needle in haystack:
            results.append({"type": "goal", "id": goal.get("id"), "status": goal.get("status"), "snippet": _snippet(goal.get("description"), needle)})
    for step in _items(snapshot, "steps"):
        haystack = f"{step.get('id') or ''} {step.get('description') or ''}".lower()
        if needle in haystack:
            results.append({
                "type": "step",
                "id": step.get("id"),
                "to": step.get("to"),
                "from": step.get("from") or [],
                "snippet": _snippet(step.get("description"), needle),
            })
    for finding in _items(snapshot, "findings"):
        haystack = f"{finding.get('id') or ''} {finding.get('title') or ''} {finding.get('description') or ''}".lower()
        if needle in haystack:
            results.append({"type": "finding", "id": finding.get("id"), "title": finding.get("title"), "snippet": _snippet(finding.get("description"), needle)})
    for hint in _items(snapshot, "hints"):
        haystack = f"{hint.get('id') or ''} {hint.get('content') or ''}".lower()
        if needle in haystack:
            results.append({"type": "hint", "id": hint.get("id"), "snippet": _snippet(hint.get("content"), needle)})
    return {
        "query": "search",
        "text": text,
        "count": len(results),
        "truncated": len(results) > limit,
        "results": results[:limit],
    }


def _neighbors(snapshot: dict[str, Any], node_id: str | None, limit: int) -> dict[str, Any]:
    if not node_id:
        raise ValueError("id is required for graph(query=\"neighbors\")")
    facts = _index(_items(snapshot, "facts"))
    goals = _index(_items(snapshot, "goals"))
    steps = _index(_items(snapshot, "steps"))
    findings = _index(_items(snapshot, "findings"))
    related_facts: set[str] = set()
    related_goals: set[str] = set()
    related_steps: set[str] = set()
    related_findings: set[str] = set()
    if node_id in facts:
        related_facts.add(node_id)
        for sid, step in steps.items():
            if node_id in [str(v) for v in step.get("from") or []] or str(step.get("to") or "") == node_id:
                related_steps.add(sid)
                if step.get("goal_id") in goals:
                    related_goals.add(str(step["goal_id"]))
                for value in step.get("from") or []:
                    related_facts.add(str(value))
                if step.get("to"):
                    related_facts.add(str(step["to"]))
        for fid, finding in findings.items():
            if str(finding.get("fact_id") or "") == node_id:
                related_findings.add(fid)
        for gid, goal in goals.items():
            if node_id in [str(v) for v in goal.get("from") or []]:
                related_goals.add(gid)
    elif node_id in goals:
        related_goals.add(node_id)
        goal = goals[node_id]
        for value in goal.get("from") or []:
            if str(value) in facts:
                related_facts.add(str(value))
        if goal.get("parent_goal_id") in goals:
            related_goals.add(str(goal["parent_goal_id"]))
        for gid, child in goals.items():
            if child.get("parent_goal_id") == node_id:
                related_goals.add(gid)
        for sid, step in steps.items():
            if step.get("goal_id") == node_id:
                related_steps.add(sid)
    elif node_id in steps:
        related_steps.add(node_id)
        step = steps[node_id]
        for value in step.get("from") or []:
            if str(value) in facts:
                related_facts.add(str(value))
        if step.get("to") in facts:
            related_facts.add(str(step["to"]))
        if step.get("goal_id") in goals:
            related_goals.add(str(step["goal_id"]))
    elif node_id in findings:
        related_findings.add(node_id)
        fact_id = str(findings[node_id].get("fact_id") or "")
        if fact_id in facts:
            related_facts.add(fact_id)
            for sid, step in steps.items():
                if str(step.get("to") or "") == fact_id:
                    related_steps.add(sid)
    else:
        raise ValueError(f"unknown graph node: {node_id}")
    return {
        "query": "neighbors",
        "id": node_id,
        "truncated": len(related_facts) + len(related_goals) + len(related_steps) + len(related_findings) > limit,
        "facts": [_fact_summary(facts[i], 500) for i in sorted(related_facts)][:limit],
        "goals": [_goal_summary(goals[i], 500) for i in sorted(related_goals)][:limit],
        "steps": [_step_summary(steps[i], 500) for i in sorted(related_steps)][:limit],
        "findings": [_finding_summary(findings[i], 500) for i in sorted(related_findings)][:limit],
    }


def query_graph(
    snapshot: dict[str, Any],
    query: str,
    *,
    node_id: str | None = None,
    text: str | None = None,
    depth: int = 1,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    name = str(query or "").strip().lower()
    bounded = _limit(limit)
    if name == "overview":
        return _overview(snapshot, bounded)
    if name == "frontier":
        return _frontier(snapshot, bounded)
    if name == "get":
        return _get(snapshot, node_id, bounded)
    if name == "search":
        return _search(snapshot, text, bounded)
    if name == "neighbors":
        return _neighbors(snapshot, node_id, bounded)
    raise ValueError(f"unknown graph query: {query!r}; use overview/frontier/get/search/neighbors")
