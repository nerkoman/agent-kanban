"""POST /api/tasks/{id}/review and the built-in review job."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from kanban_ui import main
from kanban_ui.automation import rules as rules_mod
from kanban_ui.review import REVIEW_KEY, review_rule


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
