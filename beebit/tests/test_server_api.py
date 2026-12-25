from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

from beebit.server import db
from beebit.server.app import app


@pytest.fixture
def client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(db, "_db_path", None)
    db.configure(tmp_path / "beebit.db")
    with TestClient(app) as test_client:
        yield test_client


def _create_project(client: TestClient) -> str:
    response = client.post(
        "/projects",
        json={
            "title": "test",
            "origin": "starting point",
            "goal": "finish",
            "hints": [{"content": "initial clue", "creator": "human"}],
        },
    )
    assert response.status_code == 201
    body = response.json()
    assert [fact["id"] for fact in body["facts"]] == ["origin"]
    assert body["goals"][0]["id"] == "g001"
    assert body["goals"][0]["description"] == "finish"
    return body["project"]["id"]


def _add_step(client: TestClient, project_id: str, description: str = "investigate", **extra) -> dict:
    payload = {"from": ["origin"], "description": description, "creator": "decide", **extra}
    response = client.post(f"/projects/{project_id}/steps", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def test_project_workflow_create_step_conclude_finding_complete_reopen(client: TestClient) -> None:
    project_id = _create_project(client)
    step = _add_step(client, project_id, goal_id="g001", priority=2)
    assert step["id"] == "s001" and step["priority"] == 2

    response = client.post(f"/projects/{project_id}/steps/s001/heartbeat", json={"worker": "executor"})
    assert response.status_code == 200 and response.json()["worker"] == "executor"

    response = client.post(
        f"/projects/{project_id}/steps/s001/conclude",
        json={
            "worker": "executor",
            "description": "SQL injection confirmed with UNION payload",
            "finding": {
                "title": "SQL injection in /search",
                "description": "UNION-based injection returns user rows",
                "severity": "high",
                "kind": "security_vulnerability",
                "data": {"endpoint": "/search"},
            },
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["fact"] == {"id": "f001", "description": "SQL injection confirmed with UNION payload"}
    assert body["step"]["to"] == "f001"
    assert body["finding"]["id"] == "v001"
    assert body["finding"]["fact_id"] == "f001"
    assert body["finding"]["severity"] == "high"

    project = client.get(f"/projects/{project_id}").json()
    assert [g["id"] for g in project["goals"]] == ["g001"]
    assert project["findings"][0]["title"] == "SQL injection in /search"
    assert project["steps"][0]["to"] == "f001"

    response = client.post(
        f"/projects/{project_id}/goals/g001/complete",
        json={"from": ["f001"], "description": "the confirmed fact satisfies the goal", "worker": "decide"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "completed"
    assert response.json()["from"] == ["f001"]
    assert client.get(f"/projects/{project_id}").json()["project"]["status"] == "completed"

    response = client.post(
        f"/projects/{project_id}/reopen",
        json={"description": "human correction", "creator": "human"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["project"]["status"] == "active"
    assert payload["fact"] == {"id": "f002", "description": "human correction"}
    project = client.get(f"/projects/{project_id}").json()
    assert project["goals"][0]["status"] == "active"
    assert project["goals"][0]["completion_description"] is None
    assert project["goals"][0]["from"] == []


def test_conclude_with_invalid_finding_is_atomic(client: TestClient) -> None:
    project_id = _create_project(client)
    _add_step(client, project_id)
    client.post(f"/projects/{project_id}/steps/s001/heartbeat", json={"worker": "w"})
    response = client.post(
        f"/projects/{project_id}/steps/s001/conclude",
        json={"worker": "w", "description": "fact", "finding": {"title": "t", "description": "d", "severity": "urgent"}},
    )
    assert response.status_code == 422
    project = client.get(f"/projects/{project_id}").json()
    assert [fact["id"] for fact in project["facts"]] == ["origin"]
    assert project["steps"][0]["to"] is None
    assert project["findings"] == []


def test_conclude_accepts_multiple_findings_per_fact(client: TestClient) -> None:
    project_id = _create_project(client)
    _add_step(client, project_id)
    client.post(f"/projects/{project_id}/steps/s001/heartbeat", json={"worker": "w"})
    response = client.post(
        f"/projects/{project_id}/steps/s001/conclude",
        json={
            "worker": "w",
            "description": "one response confirmed three independent discoveries",
            "findings": [
                {"title": "SQLi", "description": "d1", "severity": "high", "kind": "security_vulnerability"},
                {"title": "Leaked hash", "description": "d2", "severity": "medium", "kind": "credential", "data": {"user": "admin"}},
                {"title": "Flag", "description": "d3", "severity": "critical", "kind": "flag", "data": {"value": "FLAG{x}"}},
            ],
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["finding"] is None
    assert [item["id"] for item in body["findings"]] == ["v001", "v002", "v003"]
    assert all(item["fact_id"] == "f001" for item in body["findings"])
    assert body["findings"][1]["data"] == {"user": "admin"}
    detail = client.get(f"/projects/{project_id}").json()
    assert [(item["id"], item["fact_id"]) for item in detail["findings"]] == [
        ("v001", "f001"), ("v002", "f001"), ("v003", "f001"),
    ]

    _add_step(client, project_id, description="second")
    client.post(f"/projects/{project_id}/steps/s002/heartbeat", json={"worker": "w"})
    bad = client.post(
        f"/projects/{project_id}/steps/s002/conclude",
        json={
            "worker": "w",
            "description": "mixed shapes",
            "finding": {"title": "a", "description": "b"},
            "findings": [{"title": "c", "description": "d"}],
        },
    )
    assert bad.status_code == 422
    assert len(client.get(f"/projects/{project_id}").json()["findings"]) == 3


def test_stopping_project_releases_claims_and_decide_but_keeps_hints_writable(client: TestClient) -> None:
    project_id = _create_project(client)
    _add_step(client, project_id)
    client.post(f"/projects/{project_id}/steps/s001/heartbeat", json={"worker": "worker-a"})
    assert client.post(f"/projects/{project_id}/decide/claim", json={"worker": "decider", "trigger": "initial"}).status_code == 200

    response = client.put(f"/projects/{project_id}/status", json={"status": "stopped"})
    assert response.status_code == 200
    project = client.get(f"/projects/{project_id}").json()
    assert project["project"]["status"] == "stopped"
    assert project["project"]["decide"] is None
    assert project["steps"][0]["worker"] is None

    response = client.post(
        f"/projects/{project_id}/hints",
        json={"content": "operator note while stopped", "creator": "human"},
    )
    assert response.status_code == 201

    response = client.put(f"/projects/{project_id}/status", json={"status": "active"})
    assert response.status_code == 200
    assert response.json()["status"] == "active"


def test_step_creation_validation_and_claim_rules(client: TestClient) -> None:
    project_id = _create_project(client)
    assert client.post(
        f"/projects/{project_id}/steps",
        json={"from": ["missing"], "description": "x", "creator": "decide"},
    ).status_code == 404
    assert client.post(
        f"/projects/{project_id}/steps",
        json={"from": ["origin"], "description": "x", "creator": "decide", "goal_id": "g999"},
    ).status_code == 404
    assert client.post(
        f"/projects/{project_id}/steps",
        json={"from": ["origin"], "description": "x", "creator": "decide", "worker": "other"},
    ).status_code == 400
    assert client.post(
        f"/projects/{project_id}/steps",
        json={"from": [], "description": "x", "creator": "decide"},
    ).status_code == 422

    step = _add_step(client, project_id)
    assert client.patch(
        f"/projects/{project_id}/steps/{step['id']}", json={"priority": 5}
    ).json()["priority"] == 5
    assert client.patch(
        f"/projects/{project_id}/steps/{step['id']}", json={"abandoned": True}
    ).json()["abandoned"] is True
    # Abandoned steps cannot be claimed.
    assert client.post(f"/projects/{project_id}/steps/s001/heartbeat", json={"worker": "w"}).status_code == 409

    step2 = _add_step(client, project_id, description="second")
    client.post(f"/projects/{project_id}/steps/{step2['id']}/heartbeat", json={"worker": "w"})
    assert client.patch(f"/projects/{project_id}/steps/{step2['id']}", json={"priority": 9}).status_code == 409
    assert client.post(f"/projects/{project_id}/steps/{step2['id']}/heartbeat", json={"worker": "other"}).status_code == 409
    assert client.post(
        f"/projects/{project_id}/steps/{step2['id']}/conclude",
        json={"worker": "other", "description": "x"},
    ).status_code == 409
    assert client.post(
        f"/projects/{project_id}/steps/{step2['id']}/conclude",
        json={"worker": "w", "description": "   "},
    ).status_code == 422
    assert client.post(f"/projects/{project_id}/steps/{step2['id']}/conclude", json={"worker": "w", "description": "done"}).status_code == 200
    assert client.post(f"/projects/{project_id}/steps/{step2['id']}/conclude", json={"worker": "w", "description": "again"}).status_code == 409


def test_goal_and_subgoal_rules(client: TestClient) -> None:
    project_id = _create_project(client)
    # Sub-goal creation requires an active parent.
    assert client.post(
        f"/projects/{project_id}/goals",
        json={"description": "sub", "creator": "decide", "parent_goal_id": "g999"},
    ).status_code == 404
    response = client.post(
        f"/projects/{project_id}/goals",
        json={"description": "enumerate users", "creator": "decide", "parent_goal_id": "g001"},
    )
    assert response.status_code == 201
    assert response.json()["id"] == "g002"
    assert response.json()["parent_goal_id"] == "g001"

    # Top-level goals cannot be deleted.
    assert client.delete(f"/projects/{project_id}/goals/g001").status_code == 409
    step = _add_step(client, project_id, description="users", goal_id="g002")

    # A sub-goal with children cannot be deleted.
    response = client.post(
        f"/projects/{project_id}/goals",
        json={"description": "deeper", "creator": "decide", "parent_goal_id": "g002"},
    )
    assert response.status_code == 201
    assert client.delete(f"/projects/{project_id}/goals/g002").status_code == 409
    assert client.delete(f"/projects/{project_id}/goals/g003").status_code == 204

    # Deleting an active sub-goal moves its Steps to the parent goal.
    assert client.delete(f"/projects/{project_id}/goals/g002").status_code == 204
    detail = client.get(f"/projects/{project_id}").json()
    moved = next(item for item in detail["steps"] if item["id"] == step["id"])
    assert moved["goal_id"] == "g001"
    assert all(goal["id"] != "g002" for goal in detail["goals"])

    # Completing the top-level Goal completes the project even if sub-goals are active.
    response = client.post(
        f"/projects/{project_id}/goals/g001/complete",
        json={"from": ["f001"], "description": "x", "worker": "decide"},
    )
    assert response.status_code == 404  # f001 does not exist yet


def test_completing_a_goal_cancels_its_active_subgoals(client: TestClient) -> None:
    project_id = _create_project(client)
    _add_step(client, project_id, goal_id="g001")
    client.post(f"/projects/{project_id}/steps/s001/heartbeat", json={"worker": "w"})
    client.post(f"/projects/{project_id}/steps/s001/conclude", json={"worker": "w", "description": "fact"})

    for description, parent in (("stage", "g001"), ("sub-stage", "g002"), ("done stage", "g001")):
        response = client.post(
            f"/projects/{project_id}/goals",
            json={"description": description, "creator": "decide", "parent_goal_id": parent},
        )
        assert response.status_code == 201
    assert client.post(
        f"/projects/{project_id}/goals/g004/complete",
        json={"from": ["f001"], "description": "done", "worker": "decide"},
    ).status_code == 200
    step = _add_step(client, project_id, description="next", goal_id="g003")
    client.post(f"/projects/{project_id}/steps/{step['id']}/heartbeat", json={"worker": "runner"})

    # Completing g002 cancels active descendant g003 (kept in the graph) and abandons its open Step.
    assert client.post(
        f"/projects/{project_id}/goals/g002/complete",
        json={"from": ["f001"], "description": "stage done", "worker": "decide"},
    ).status_code == 200
    detail = client.get(f"/projects/{project_id}").json()
    goals = {goal["id"]: goal for goal in detail["goals"]}
    assert goals["g002"]["status"] == "completed"
    assert goals["g003"]["status"] == "canceled"
    assert goals["g004"]["status"] == "completed"
    moved = next(item for item in detail["steps"] if item["id"] == step["id"])
    assert moved["abandoned"] is True and moved["worker"] is None
    # The worker's next heartbeat fails (409) and its lease then stops the process.
    assert client.post(
        f"/projects/{project_id}/steps/{step['id']}/heartbeat", json={"worker": "runner"}
    ).status_code == 409

    # A canceled Goal cannot be completed or updated.
    assert client.post(
        f"/projects/{project_id}/goals/g003/complete",
        json={"from": ["f001"], "description": "x", "worker": "decide"},
    ).status_code == 409
    assert client.patch(
        f"/projects/{project_id}/goals/g003",
        json={"priority": 5},
    ).status_code == 409

    # Completing the top-level Goal also cancels still-active Sub Goals.
    assert client.post(
        f"/projects/{project_id}/goals",
        json={"description": "late stage", "creator": "decide", "parent_goal_id": "g001"},
    ).status_code == 201
    active = _add_step(client, project_id, description="late", goal_id="g005")
    assert client.post(
        f"/projects/{project_id}/goals/g001/complete",
        json={"from": ["f001"], "description": "top done", "worker": "decide"},
    ).status_code == 200
    detail = client.get(f"/projects/{project_id}").json()
    assert detail["project"]["status"] == "completed"
    goals = {goal["id"]: goal for goal in detail["goals"]}
    assert goals["g005"]["status"] == "canceled"
    late = next(item for item in detail["steps"] if item["id"] == active["id"])
    assert late["abandoned"] is True


def test_all_top_level_goals_must_be_completed(client: TestClient) -> None:
    project_id = _create_project(client)
    _add_step(client, project_id)
    client.post(f"/projects/{project_id}/steps/s001/heartbeat", json={"worker": "w"})
    client.post(f"/projects/{project_id}/steps/s001/conclude", json={"worker": "w", "description": "fact"})
    response = client.post(
        f"/projects/{project_id}/goals",
        json={"description": "second top-level condition", "creator": "human"},
    )
    assert response.status_code == 201
    assert response.json()["id"] == "g002"

    response = client.post(
        f"/projects/{project_id}/goals/g001/complete",
        json={"from": ["f001"], "description": "first done", "worker": "decide"},
    )
    assert response.status_code == 200
    assert client.get(f"/projects/{project_id}").json()["project"]["status"] == "active"
    response = client.post(
        f"/projects/{project_id}/goals/g002/complete",
        json={"from": ["f001"], "description": "second done", "worker": "decide"},
    )
    assert response.status_code == 200
    assert client.get(f"/projects/{project_id}").json()["project"]["status"] == "completed"
    # Completed projects reject new work and direct status changes.
    assert client.post(
        f"/projects/{project_id}/steps",
        json={"from": ["f001"], "description": "late", "creator": "decide"},
    ).status_code == 403
    assert client.put(f"/projects/{project_id}/status", json={"status": "active"}).status_code == 409
    assert client.post(
        f"/projects/{project_id}/goals/g001/complete",
        json={"from": ["f001"], "description": "again", "worker": "decide"},
    ).status_code == 403


def test_expired_step_and_decide_leases_can_be_reclaimed(client: TestClient) -> None:
    project_id = _create_project(client)
    _add_step(client, project_id)
    client.post(f"/projects/{project_id}/steps/s001/heartbeat", json={"worker": "worker-a"})
    client.post(f"/projects/{project_id}/decide/claim", json={"worker": "decider-a", "trigger": "initial"})

    with db.get_conn() as conn:
        conn.execute(
            "UPDATE steps SET last_heartbeat_at = '2020-01-01T00:00:00Z' WHERE project_id = ?", (project_id,)
        )
        conn.execute(
            "UPDATE projects SET decide_last_heartbeat_at = '2020-01-01T00:00:00Z' WHERE id = ?", (project_id,)
        )

    response = client.post(f"/projects/{project_id}/steps/s001/heartbeat", json={"worker": "worker-b"})
    assert response.status_code == 200 and response.json()["worker"] == "worker-b"
    response = client.post(f"/projects/{project_id}/decide/claim", json={"worker": "decider-b", "trigger": "initial"})
    assert response.status_code == 200 and response.json()["decide"]["worker"] == "decider-b"


def test_live_decide_lease_rejects_competing_worker_and_heartbeats(client: TestClient) -> None:
    project_id = _create_project(client)
    response = client.post(f"/projects/{project_id}/decide/claim", json={"worker": "a", "trigger": "initial"})
    assert response.status_code == 200
    assert response.json()["decide"]["worker"] == "a"
    assert client.post(f"/projects/{project_id}/decide/claim", json={"worker": "b", "trigger": "initial"}).status_code == 409
    # The same worker may re-claim idempotently.
    assert client.post(f"/projects/{project_id}/decide/claim", json={"worker": "a", "trigger": "initial"}).status_code == 200
    assert client.post(f"/projects/{project_id}/decide/heartbeat", json={"worker": "b"}).status_code == 409
    assert client.post(f"/projects/{project_id}/decide/heartbeat", json={"worker": "a"}).status_code == 200
    assert client.post(f"/projects/{project_id}/decide/release", json={"worker": "b"}).status_code == 409
    assert client.post(f"/projects/{project_id}/decide/release", json={"worker": "a"}).status_code == 200
    assert client.get(f"/projects/{project_id}").json()["project"]["decide"] is None


def test_settings_and_export_are_backed_by_the_same_database(client: TestClient) -> None:
    response = client.get("/settings")
    assert response.status_code == 200
    body = response.json()
    assert body["step_timeout"] == 30 and body["decide_timeout"] == 30
    response = client.put(
        "/settings",
        json={
            "step_timeout": 45,
            "decide_timeout": 60,
            "agent": {
                "provider": "openai",
                "base_url": "https://api.example.com/v1",
                "model": "demo",
                "api_key": "sk-secret",
                "context_window": 100000,
                "max_tokens": 4096,
                "temperature": 0.2,
                "request_timeout": 60,
            },
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["step_timeout"] == 45 and body["decide_timeout"] == 60
    assert body["api_key_configured"] is True
    assert body["api_key_hint"].startswith("sk-")
    assert "sk-secret" not in response.text

    # A blank key keeps the stored key for the same base URL.
    payload = {
        "step_timeout": 45,
        "decide_timeout": 60,
        "agent": {
            "provider": "openai",
            "base_url": "https://api.example.com/v1",
            "model": "demo",
            "api_key": "",
            "context_window": 100000,
            "max_tokens": 4096,
            "temperature": 0.2,
            "request_timeout": 60,
        },
    }
    assert client.put("/settings", json=payload).status_code == 200
    assert client.get("/settings").json()["api_key_configured"] is True
    payload["agent"]["base_url"] = "https://other.example.com/v1"
    assert client.put("/settings", json=payload).status_code == 400

    project_id = _create_project(client)
    _add_step(client, project_id, goal_id="g001")
    export = client.get(f"/projects/{project_id}/export?format=yaml").text
    assert "goals:" in export and "steps:" in export and "origin: starting point" in export
    assert "intent" not in export.lower()
    timeline = client.get(f"/projects/{project_id}/export?format=timeline").text
    assert "GOAL" in timeline and "STEP DECLARED s001" in timeline
    assert client.get(f"/projects/{project_id}/export?format=xml").status_code == 400


def test_project_creation_validates_required_fields(client: TestClient) -> None:
    for payload in (
        {"title": "", "origin": "o", "goal": "g"},
        {"title": "t", "origin": "   ", "goal": "g"},
        {"title": "t", "origin": "o", "goal": "g", "hints": [{"content": "", "creator": "human"}]},
    ):
        assert client.post("/projects", json=payload).status_code == 422
    assert client.get("/projects/nope").status_code == 404
    assert client.delete("/projects/nope").status_code == 404


def test_decide_worker_header_must_hold_the_decide_lease(client: TestClient) -> None:
    project_id = _create_project(client)
    assert client.post(
        f"/projects/{project_id}/decide/claim", json={"worker": "decider", "trigger": "initial"}
    ).status_code == 200
    ok_headers = {"X-Beebit-Decide-Worker": "decider"}
    bad_headers = {"X-Beebit-Decide-Worker": "intruder"}

    response = client.post(
        f"/projects/{project_id}/steps",
        json={"from": ["origin"], "description": "x", "creator": "decider"},
        headers=ok_headers,
    )
    assert response.status_code == 201, response.text
    step_id = response.json()["id"]
    assert client.post(
        f"/projects/{project_id}/steps",
        json={"from": ["origin"], "description": "y", "creator": "intruder"},
        headers=bad_headers,
    ).status_code == 409
    assert client.patch(
        f"/projects/{project_id}/steps/{step_id}", json={"priority": 3}, headers=bad_headers
    ).status_code == 409
    assert client.patch(
        f"/projects/{project_id}/steps/{step_id}", json={"priority": 4}, headers=ok_headers
    ).json()["priority"] == 4
    # Header-less calls keep working for people and the dispatcher's JSON-plan path.
    assert client.patch(
        f"/projects/{project_id}/steps/{step_id}", json={"priority": 5}
    ).json()["priority"] == 5

    goal = client.post(
        f"/projects/{project_id}/goals",
        json={"description": "sub", "creator": "decider", "parent_goal_id": "g001"},
        headers=ok_headers,
    )
    assert goal.status_code == 201, goal.text
    sub_id = goal.json()["id"]
    assert client.post(
        f"/projects/{project_id}/goals",
        json={"description": "nope", "creator": "x", "parent_goal_id": "g001"},
        headers=bad_headers,
    ).status_code == 409
    assert client.patch(
        f"/projects/{project_id}/goals/{sub_id}", json={"priority": 2}, headers=bad_headers
    ).status_code == 409
    assert client.patch(
        f"/projects/{project_id}/goals/{sub_id}", json={"priority": 2}, headers=ok_headers
    ).json()["priority"] == 2
    assert client.delete(f"/projects/{project_id}/goals/{sub_id}", headers=bad_headers).status_code == 409
    assert client.delete(f"/projects/{project_id}/goals/{sub_id}", headers=ok_headers).status_code == 204

    client.post(f"/projects/{project_id}/steps/{step_id}/heartbeat", json={"worker": "executor"})
    assert client.post(
        f"/projects/{project_id}/steps/{step_id}/conclude",
        json={"worker": "executor", "description": "a confirmed fact"},
    ).status_code == 200
    assert client.post(
        f"/projects/{project_id}/goals/g001/complete",
        json={"from": ["f001"], "description": "done", "worker": "decider"},
        headers=bad_headers,
    ).status_code == 409

    # Once the Decide lease is released, an old Decide worker can no longer write.
    assert client.post(f"/projects/{project_id}/decide/release", json={"worker": "decider"}).status_code == 200
    assert client.post(
        f"/projects/{project_id}/steps",
        json={"from": ["f001"], "description": "late", "creator": "decider"},
        headers=ok_headers,
    ).status_code == 409
    assert client.post(
        f"/projects/{project_id}/goals/g001/complete",
        json={"from": ["f001"], "description": "done", "worker": "decider"},
        headers=ok_headers,
    ).status_code == 409

    assert client.post(
        f"/projects/{project_id}/decide/claim", json={"worker": "decider", "trigger": "initial"}
    ).status_code == 200
    assert client.post(
        f"/projects/{project_id}/goals/g001/complete",
        json={"from": ["f001"], "description": "done", "worker": "decider"},
        headers=ok_headers,
    ).status_code == 200
