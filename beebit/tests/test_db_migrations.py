from __future__ import annotations

from beebit.server import db


def test_configure_creates_fresh_fgs_schema_without_legacy_tables(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(db, "_db_path", None)
    path = tmp_path / "beebit.db"
    db.configure(path)

    with db.get_conn() as conn:
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert {
            "settings", "projects", "facts", "goals", "goal_sources", "steps",
            "step_sources", "findings", "hints", "counters", "scoped_counters",
        } <= tables
        assert "intents" not in tables
        assert "intent_sources" not in tables

        settings = conn.execute(
            "SELECT step_timeout, decide_timeout, agent_provider, agent_model FROM settings WHERE rowid = 1"
        ).fetchone()
        assert settings["step_timeout"] == 30
        assert settings["decide_timeout"] == 30
        assert settings["agent_provider"] == "openai"

        step_columns = {row["name"] for row in conn.execute("PRAGMA table_info(steps)")}
        assert {"goal_id", "priority", "abandoned", "to_fact_id", "worker"} <= step_columns
        goal_columns = {row["name"] for row in conn.execute("PRAGMA table_info(goals)")}
        assert {"parent_goal_id", "status", "completion_description", "completed_by"} <= goal_columns
        finding_columns = {row["name"] for row in conn.execute("PRAGMA table_info(findings)")}
        assert {"title", "description", "severity", "kind", "data_json", "fact_id"} <= finding_columns
        project_columns = {row["name"] for row in conn.execute("PRAGMA table_info(projects)")}
        assert {"decide_worker", "decide_trigger", "decide_started_at", "decide_last_heartbeat_at"} <= project_columns
        assert "reason_worker" not in project_columns


def test_configure_keeps_existing_data_and_defaults_when_reopened(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(db, "_db_path", None)
    path = tmp_path / "beebit.db"
    db.configure(path)
    with db.get_conn() as conn:
        conn.execute("UPDATE settings SET step_timeout = 77 WHERE rowid = 1")
        conn.execute(
            "INSERT INTO projects (id, title, status, created_at) VALUES ('proj_001', 'kept', 'active', '2026-01-01T00:00:00Z')"
        )

    monkeypatch.setattr(db, "_db_path", None)
    db.configure(path)
    with db.get_conn() as conn:
        assert conn.execute("SELECT step_timeout FROM settings WHERE rowid = 1").fetchone()[0] == 77
        assert conn.execute("SELECT title FROM projects WHERE id = 'proj_001'").fetchone()[0] == "kept"


def test_foreign_keys_cascade_from_project_delete(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(db, "_db_path", None)
    db.configure(tmp_path / "beebit.db")
    with db.get_conn() as conn:
        conn.execute(
            "INSERT INTO projects (id, title, status, created_at) VALUES ('p1', 't', 'active', '2026-01-01T00:00:00Z')"
        )
        conn.execute("INSERT INTO facts (id, project_id, description) VALUES ('origin', 'p1', 'o')")
        conn.execute(
            "INSERT INTO goals (id, project_id, description, status, priority, created_at) "
            "VALUES ('g001', 'p1', 'g', 'active', 0, '2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO steps (id, project_id, description, creator, created_at) "
            "VALUES ('s001', 'p1', 's', 'decide', '2026-01-01T00:00:00Z')"
        )
        conn.execute("INSERT INTO step_sources (step_id, project_id, fact_id) VALUES ('s001', 'p1', 'origin')")
        conn.execute(
            "INSERT INTO findings (id, project_id, title, description, created_at) "
            "VALUES ('v001', 'p1', 'f', 'd', '2026-01-01T00:00:00Z')"
        )
        conn.execute("DELETE FROM projects WHERE id = 'p1'")
        for table in ("facts", "goals", "steps", "step_sources", "findings"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
