from __future__ import annotations

import sqlite3

import pytest

from kanban_store import Store


def _history(store: Store, task_id: str):
    return store.get_task(task_id).history


def test_kanban_db_env_is_honoured(tmp_path, monkeypatch):
    target = tmp_path / "nested" / "board.db"
    monkeypatch.setenv("KANBAN_DB", str(target))
    s = Store()
    try:
        assert s.db_path == target
        assert target.exists()
    finally:
        s.close()


def test_update_with_same_values_writes_no_history(store):
    t = store.create_task("A", project_id="proj", priority="high")
    before = len(_history(store, t.id))
    store.update_fields(t.id, actor="automation", priority="high")
    store.update_fields(t.id, actor="automation", title="A", size="M")
    assert len(_history(store, t.id)) == before


def test_update_records_only_changed_fields(store):
    t = store.create_task("A", project_id="proj")
    store.update_fields(t.id, actor="u", priority="high", size="M", description="new")
    last = _history(store, t.id)[-1]
    assert last.action == "update"
    assert last.comment == "priority: normal → high; description"


def test_empty_external_blocker_clears_it(store):
    t = store.create_task("A", project_id="proj", external_blocker="DBA approval")
    store.update_fields(t.id, actor="u", external_blocker="")
    assert store.get_task(t.id).external_blocker is None


def test_create_rejects_unknown_project(store):
    with pytest.raises(ValueError, match="unknown project: nope"):
        store.create_task("A", project_id="nope")


@pytest.mark.parametrize("links,msg", [
    ([{"value": "x"}], "type must be one of"),
    ([{"type": "url"}], "value must be a non-empty string"),
    ([{"type": "bogus", "value": "x"}], "type must be one of"),
    (["not-a-dict"], "must be an object"),
])
def test_create_validates_links(store, links, msg):
    with pytest.raises(ValueError, match=msg):
        store.create_task("A", project_id="proj", links=links)


def test_create_accepts_link_type_alias_and_plan_links(store):
    t = store.create_task("A", project_id="proj", links=[
        {"link_type": "plan", "value": "~/.claude/plans/x.md"},
        {"type": "url", "value": "https://example.com"},
    ])
    assert {(ln["type"], ln["value"]) for ln in store.get_task(t.id).links} == {
        ("plan", "~/.claude/plans/x.md"), ("url", "https://example.com"),
    }


def test_add_link_unknown_task_is_keyerror(store):
    with pytest.raises(KeyError):
        store.add_link("T-999", "url", "https://example.com")


def test_same_status_move_keeps_moved_at_and_history(store):
    t = store.create_task("A", project_id="proj", status="blocked")
    n = len(_history(store, t.id))
    moved = store.move_task(t.id, "blocked", actor="u", column_order=0)
    assert moved.moved_at == t.moved_at
    assert len(_history(store, t.id)) == n
    store.move_task(t.id, "blocked", actor="u", comment="still waiting")
    last = _history(store, t.id)[-1]
    assert (last.action, last.comment) == ("comment", "still waiting")


def test_drag_index_renumbers_column(store):
    ids = [store.create_task(f"T{i}", project_id="proj").id for i in range(3)]
    store.move_task(ids[2], "backlog", actor="u", column_order=0)
    order = [t.id for t in store.list_tasks(status="backlog", project_id="proj")]
    assert order == [ids[2], ids[0], ids[1]]
    other = store.create_task("X", project_id="proj", status="done")
    store.move_task(other.id, "backlog", actor="u", column_order=1)
    order = [t.id for t in store.list_tasks(status="backlog", project_id="proj")]
    assert order == [ids[2], other.id, ids[0], ids[1]]


def test_assign_is_noop_when_unchanged(store):
    t = store.create_task("A", project_id="proj")
    store.assign_task(t.id, "agent:dev", actor="pipeline")
    store.assign_task(t.id, "agent:dev", actor="pipeline")
    assigns = [h for h in _history(store, t.id) if h.action == "assign"]
    assert len(assigns) == 1
    assert store.assign_task(t.id, "", actor="u").assignee is None


def test_blockers_validation(store):
    a = store.create_task("A", project_id="proj")
    b = store.create_task("B", project_id="proj")
    with pytest.raises(ValueError, match="unknown blocker"):
        store.set_blockers(a.id, ["T-999"])
    with pytest.raises(ValueError, match="cannot block itself"):
        store.set_blockers(a.id, [a.id])
    assert store.set_blockers(a.id, [b.id, b.id]) == [b.id]
    with pytest.raises(ValueError, match="cycle"):
        store.set_blockers(b.id, [a.id])
    with pytest.raises(KeyError):
        store.set_blockers("T-999", [])


def test_history_limit_and_pages(store):
    t = store.create_task("A", project_id="proj")
    for i in range(25):
        store.add_comment(t.id, f"c{i}", actor="u")
    full = store.get_task(t.id)
    assert full.history_total == 26 and len(full.history) == 26
    short = store.get_task(t.id, history_limit=5)
    assert short.history_total == 26
    assert [h.comment for h in short.history] == ["c20", "c21", "c22", "c23", "c24"]
    page, total = store.history(t.id, limit=10)
    assert total == 26 and page[-1].comment == "c24"
    older, _ = store.history(t.id, limit=10, before_id=page[0].id)
    assert older[-1].id < page[0].id


def test_archive_hides_task_but_keeps_status(store):
    t = store.create_task("A", project_id="proj", status="done")
    store.archive_task(t.id, actor="automation")
    assert store.list_tasks(project_id="proj") == []
    archived = store.list_tasks(project_id="proj", include_archived=True)
    assert [(x.id, x.status) for x in archived] == [(t.id, "done")]
    assert store.list_projects()[0].task_counts == {}
    store.archive_task(t.id, archived=False, actor="u")
    assert [x.id for x in store.list_tasks(project_id="proj")] == [t.id]
    actions = [h.action for h in _history(store, t.id)]
    assert actions == ["create", "archive", "unarchive"]


def test_migration_from_v4_database(tmp_path):
    """A database created by v0.1.x gains archived_at and rule_firings."""
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL,
            color TEXT NOT NULL DEFAULT '#F10D30', icon TEXT NOT NULL DEFAULT '',
            sort_order INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0,
            path TEXT, created_at TEXT NOT NULL);
        CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'backlog', priority TEXT NOT NULL DEFAULT 'normal',
            size TEXT NOT NULL DEFAULT 'M', assignee TEXT, description TEXT NOT NULL DEFAULT '',
            acceptance TEXT NOT NULL DEFAULT '', external_blocker TEXT,
            created_at TEXT NOT NULL, moved_at TEXT NOT NULL,
            column_order INTEGER NOT NULL DEFAULT 0, project_id TEXT NOT NULL DEFAULT 'default');
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta VALUES ('schema_version', '4'), ('next_id', '2');
        INSERT INTO projects VALUES ('p', 'P', '#000', 'P', 0, 0, NULL, '2026-01-01T00:00:00+00:00');
        INSERT INTO tasks (id, title, created_at, moved_at, project_id)
            VALUES ('T-001', 'old', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', 'p');
    """)
    conn.commit()
    conn.close()
    s = Store(db)
    try:
        t = s.get_task("T-001")
        assert t.archived_at is None and t.title == "old"
        assert s._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "7"
        s.record_rule_firing("r", "T-001", t.moved_at)
        assert s.rule_last_fired("r", "T-001", t.moved_at) is not None
    finally:
        s.close()


def test_migration_v7_adds_auto_merge(store, tmp_path):
    assert store._conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "7"
    assert store.get_project("proj").auto_merge is False

    db = tmp_path / "v6.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL,
            color TEXT NOT NULL DEFAULT '#F10D30', icon TEXT NOT NULL DEFAULT '',
            sort_order INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0,
            path TEXT, created_at TEXT NOT NULL);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta VALUES ('schema_version', '6'), ('next_id', '1');
        INSERT INTO projects VALUES ('p', 'P', '#000', 'P', 0, 0, NULL, '2026-01-01T00:00:00+00:00');
    """)
    conn.commit()
    conn.close()
    s = Store(db)
    try:
        cols = {r[1] for r in s._conn.execute("PRAGMA table_info(projects)").fetchall()}
        assert "auto_merge" in cols
        assert s.get_project("p").auto_merge is False
        assert s._conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "7"
    finally:
        s.close()


def test_update_project_auto_merge(store):
    assert store.update_project("proj", auto_merge=True).auto_merge is True
    assert store.get_project("proj").auto_merge is True
    assert store.update_project("proj", name="X").auto_merge is True
    assert {p.id: p.auto_merge for p in store.list_projects()}["proj"] is True
    assert store.update_project("proj", auto_merge=False).auto_merge is False


# ---------------------------------------------------------------------------
# Agent status
# ---------------------------------------------------------------------------


def test_agent_status_roundtrip(store):
    t = store.create_task("A", project_id="proj")
    st = store.set_agent_status(
        t.id, state="question", detail="Q?", ci="pending", pr_number=93,
        source="agent:kanban-sync",
    )
    got = store.get_agent_status(t.id)
    assert got == st
    assert (got.state, got.detail, got.ci, got.pr_number, got.source) == (
        "question", "Q?", "pending", 93, "agent:kanban-sync")
    from datetime import datetime
    datetime.fromisoformat(got.updated_at)
    assert store.get_task(t.id).agent["state"] == "question"


def test_agent_status_upsert_and_clear(store):
    t = store.create_task("A", project_id="proj")
    store.set_agent_status(t.id, state="question", detail="Q?", ci="pending",
                           pr_number=93, pr_url="u", worktree="w", source="s1")
    store.set_agent_status(t.id, state="idle", source="s2")
    got = store.get_agent_status(t.id)
    assert (got.state, got.detail, got.ci, got.pr_number, got.pr_url,
            got.worktree, got.source) == ("idle", None, "none", None, None, None, "s2")
    assert store.clear_agent_status(t.id) is True
    assert store.get_agent_status(t.id) is None
    assert store.clear_agent_status(t.id) is False


def test_agent_status_validation(store):
    t = store.create_task("A", project_id="proj")
    with pytest.raises(ValueError):
        store.set_agent_status(t.id, state="busy", source="s")
    with pytest.raises(ValueError):
        store.set_agent_status(t.id, state="idle", ci="red", source="s")
    with pytest.raises(ValueError):
        store.set_agent_status(t.id, state="idle", detail="x" * 2001, source="s")
    with pytest.raises(KeyError):
        store.set_agent_status("T-nope", state="idle", source="s")
    store.set_agent_status(t.id, state="idle", detail="x" * 2000, source="s")


def test_agent_status_not_in_history(store):
    t = store.create_task("A", project_id="proj")
    before = store.get_task(t.id).history_total
    store.set_agent_status(t.id, state="working", source="s")
    assert store.get_task(t.id).history_total == before
    store.clear_agent_status(t.id)
    assert store.get_task(t.id).history_total == before


def test_agent_statuses_batch(store):
    a = store.create_task("A", project_id="proj")
    b = store.create_task("B", project_id="proj")
    c = store.create_task("C", project_id="proj")
    store.set_agent_status(a.id, state="working", source="s")
    store.set_agent_status(b.id, state="gone", source="s")
    got = store.agent_statuses([a.id, b.id, c.id])
    assert set(got) == {a.id, b.id}
    assert got[b.id].state == "gone"
    assert store.agent_statuses([]) == {}


def test_agent_status_migration_v6(store):
    row = store._conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'").fetchone()
    assert row["value"] == "7"
    assert store._conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='task_agent_status'").fetchone()
    t = store.create_task("A", project_id="proj")
    store.set_agent_status(t.id, state="working", source="s")
    store._conn.execute("DELETE FROM tasks WHERE id=?", (t.id,))
    assert store.get_agent_status(t.id) is None


def _needs_me(store, pid):
    return {p.id: p.needs_me for p in store.list_projects()}[pid]


def test_needs_me_counts_question_and_approval(store):
    store.create_project("other", "Other")
    for state in ("question", "approval", "idle", "working"):
        t = store.create_task(state, project_id="proj")
        store.set_agent_status(t.id, state=state, source="s")
    t = store.create_task("o", project_id="other")
    store.set_agent_status(t.id, state="question", source="s")
    assert _needs_me(store, "proj") == 2
    assert _needs_me(store, "other") == 1


def test_needs_me_skips_stale(store):
    from datetime import datetime, timedelta, timezone

    def ago(minutes):
        return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(
            timespec="seconds")

    t = store.create_task("A", project_id="proj")
    store.set_agent_status(t.id, state="question", source="s")
    store._conn.execute(
        "UPDATE task_agent_status SET updated_at=? WHERE task_id=?", (ago(10), t.id))
    assert _needs_me(store, "proj") == 0
    store._conn.execute(
        "UPDATE task_agent_status SET updated_at=? WHERE task_id=?", (ago(4), t.id))
    assert _needs_me(store, "proj") == 1


def test_needs_me_skips_archived_cards(store):
    t = store.create_task("A", project_id="proj")
    store.set_agent_status(t.id, state="question", source="s")
    assert _needs_me(store, "proj") == 1
    store.archive_task(t.id)
    assert _needs_me(store, "proj") == 0
