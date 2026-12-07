"""POST /api/tasks/{id}/review and the built-in review job."""
from __future__ import annotations

import itertools
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kanban_ui import main
from kanban_ui.automation import rules as rules_mod
from kanban_ui.review import REVIEW_KEY, review_rule

from .conftest import wait_until


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        if main._store.get_project("rv") is None:
            main._store.create_project("rv", "RV")
        yield c


@pytest.fixture
def started(monkeypatch):
    """Record jobs instead of spawning; recorded jobs count as running."""
    jobs: list[dict] = []

    def fake_start(self, job):
        jobs.append(job)
        self._running[(job["key"], job["task_id"])] = {**job, "pid": None, "started_at": "now"}

    monkeypatch.setattr(rules_mod.CommandRunner, "_start", fake_start)
    yield jobs
    for k in [k for k in rules_mod._commands._running if k[0] == REVIEW_KEY]:
        rules_mod._commands._running.pop(k)
    rules_mod._commands._queues.pop(REVIEW_KEY, None)
    for row in main._store.list_command_jobs():
        if row["rule_key"] == REVIEW_KEY:
            main._store.delete_command_job(REVIEW_KEY, row["task_id"])


def _card(status="testing", pr=True):
    t = main._store.create_task("review me", project_id="rv", status=status)
    if pr:
        main._store.set_agent_status(t.id, state="working", source="test", pr_url="https://github.com/o/r/pull/1")
    return t


def test_review_refused_outside_testing(client, started):
    t = _card("approved")
    r = client.post(f"/api/tasks/{t.id}/review")
    assert r.status_code == 409 and "testing" in r.json()["detail"]
    assert started == []


def test_review_refused_without_pr(client, started):
    t = _card(pr=False)
    r = client.post(f"/api/tasks/{t.id}/review")
    assert r.status_code == 409 and "PR" in r.json()["detail"]


def test_review_unknown_card(client, started):
    assert client.post("/api/tasks/nope/review").status_code == 404


def test_review_submits_job(client, started):
    t = _card()
    r = client.post(f"/api/tasks/{t.id}/review")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert [j["key"] for j in started] == [REVIEW_KEY]
    assert started[0]["args"][-2:] == [t.id, "button"]
    board = client.get("/api/board", params={"project": "rv"}).json()
    card = next(c for col in board["tasks"].values() for c in col if c["id"] == t.id)
    assert card["running"] == ["review"]


def test_review_uses_pr_link(client, started):
    t = main._store.create_task("linked", project_id="rv", status="testing")
    main._store.add_link(t.id, "pr", "https://github.com/o/r/pull/2")
    assert client.post(f"/api/tasks/{t.id}/review").status_code == 200


def test_review_refused_when_already_running(client, started):
    t = _card()
    assert client.post(f"/api/tasks/{t.id}/review").status_code == 200
    r = client.post(f"/api/tasks/{t.id}/review")
    assert r.status_code == 409 and "already" in r.json()["detail"]
    assert len(started) == 1


def test_restore_keeps_review_jobs(started):
    store = main._store
    t = _card()
    store.save_command_job(REVIEW_KEY, t.id, state="queued", rule_name="review",
                           ctx={"task_id": t.id, "mode": "button",
                                "project_id": "rv", "title": "x"})
    runner = rules_mod.CommandRunner()
    runner.restore(store, [])
    assert runner.orphans == []
    assert [j["key"] for j in started] == [REVIEW_KEY]


def test_review_rule_shape():
    rule = review_rule()
    assert rule["id"] == REVIEW_KEY and rule["name"] == "review"
    assert rule["action"]["args"][-2:] == ["{task_id}", "{mode}"]
    assert rule["action"]["log_file"].endswith("review.log")


def test_review_real_start_path(client, monkeypatch):
    """Unmocked _start (needs the event loop); only the process body is stubbed."""
    async def fake_run(self, job):
        return None

    monkeypatch.setattr(rules_mod.CommandRunner, "_run", fake_run)
    t = _card()
    try:
        r = client.post(f"/api/tasks/{t.id}/review")
        assert r.status_code == 200
        assert main._store.command_runs(REVIEW_KEY, t.id) == 1
    finally:
        rules_mod._commands._running.pop((REVIEW_KEY, t.id), None)


# ---- auto-merge trigger ----------------------------------------------------

_pids = itertools.count()
PR = "https://github.com/o/r/pull/9"


@pytest.fixture
def auto_project(client):
    pid = f"rva{next(_pids)}"
    main._store.create_project(pid, pid.upper())
    main._store.update_project(pid, auto_merge=True)
    return pid


def _auto_card(pid, status="testing"):
    return main._store.create_task("auto me", project_id=pid, status=status)


def _put_status(client, task_id, ci="success", pr=PR):
    r = client.put(f"/api/tasks/{task_id}/agent-status",
                   json={"state": "working", "pr_url": pr, "ci": ci})
    assert r.status_code == 200, r.text


def _finish(started):
    for k in [k for k in rules_mod._commands._running if k[0] == REVIEW_KEY]:
        rules_mod._commands._running.pop(k)
    started.clear()


def test_auto_fires_on_ci_success(client, started, auto_project):
    t = _auto_card(auto_project)
    _put_status(client, t.id, ci="pending")
    assert started == []
    _put_status(client, t.id)
    assert [j["key"] for j in started] == [REVIEW_KEY]
    assert started[0]["args"][-2:] == [t.id, "auto"]


def test_auto_fires_once_per_stay(client, started, auto_project):
    t = _auto_card(auto_project)
    _put_status(client, t.id)
    assert len(started) == 1
    _finish(started)
    _put_status(client, t.id)
    assert started == []
    time.sleep(1.1)  # moved_at has one-second resolution
    main._store.move_task(t.id, "in_progress", actor="test")
    main._store.move_task(t.id, "testing", actor="test")
    _put_status(client, t.id)
    assert len(started) == 1


@pytest.mark.parametrize("case", ["off", "paused", "pending", "none"])
def test_auto_not_when_off_paused_or_not_green(client, started, auto_project, case):
    t = _auto_card(auto_project)
    ci = case if case in ("pending", "none") else "success"
    if case == "off":
        main._store.update_project(auto_project, auto_merge=False)
    rules_file = Path(os.environ["KANBAN_RULES_FILE"])
    if case == "paused":
        client.post("/api/automation/pause", json={"paused": True})
    try:
        _put_status(client, t.id, ci=ci)
        # let the event feed drain while the flag is still set
        assert wait_until(lambda: main._feed.cursor == main._store.max_history_id())
    finally:
        rules_file.unlink(missing_ok=True)
        rules_mod._status["paused"] = False
    assert started == []


def test_auto_on_move_into_testing(client, started, auto_project):
    t = _auto_card(auto_project, status="in_progress")
    _put_status(client, t.id)
    assert started == []
    main._store.move_task(t.id, "testing", actor="test")
    assert wait_until(lambda: len(started) == 1)
    assert started[0]["args"][-2:] == [t.id, "auto"]


def test_enabling_auto_picks_up_ready_cards(client, started, auto_project):
    main._store.update_project(auto_project, auto_merge=False)
    a, b = _auto_card(auto_project), _auto_card(auto_project)
    for t in (a, b):
        _put_status(client, t.id)
    assert started == []
    r = client.patch(f"/api/projects/{auto_project}", json={"auto_merge": True})
    assert r.status_code == 200
    # the concurrency cap queues the second job: one started, one persisted
    queued = [j["task_id"] for j in main._store.list_command_jobs()
              if j["rule_key"] == REVIEW_KEY and j["state"] == "queued"]
    assert sorted([j["task_id"] for j in started] + queued) == sorted([a.id, b.id])


def test_auto_real_start_path(client, monkeypatch, auto_project):
    """Unmocked _start from the async handlers; only the process body is stubbed."""
    async def fake_run(self, job):
        return None

    monkeypatch.setattr(rules_mod.CommandRunner, "_run", fake_run)
    t = _auto_card(auto_project)
    try:
        _put_status(client, t.id)
        assert main._store.command_runs(REVIEW_KEY, t.id) == 1
    finally:
        rules_mod._commands._running.pop((REVIEW_KEY, t.id), None)


def test_auto_needs_a_pr(client, started, auto_project):
    t = _auto_card(auto_project)
    r = client.put(f"/api/tasks/{t.id}/agent-status", json={"state": "working", "ci": "success"})
    assert r.status_code == 200
    assert started == []
    assert main._store.rule_last_fired("builtin:review-auto", t.id, t.moved_at) is None
    _put_status(client, t.id)
    assert len(started) == 1


def test_queued_review_is_visible_on_board(client, started):
    """With one reviewer slot, a second review waits — and the card says so."""
    first, second = _card(), _card()
    assert client.post(f"/api/tasks/{first.id}/review").status_code == 200
    r = client.post(f"/api/tasks/{second.id}/review")
    assert r.status_code == 200
    assert r.json()["queued"] == {"rule": "review", "position": 1}
    assert "queued" in r.json()["result"].lower()
    board = client.get("/api/board", params={"project": "rv"}).json()
    cards = {c["id"]: c for col in board["tasks"].values() for c in col}
    assert cards[first.id]["running"] == ["review"] and cards[first.id]["queued"] == []
    assert cards[second.id]["running"] == []
    assert cards[second.id]["queued"] == [{"rule": "review", "position": 1}]
