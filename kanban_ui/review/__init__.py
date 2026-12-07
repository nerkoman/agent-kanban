"""Built-in review job: ``python -m kanban_ui.review <task_id> <mode>``.

The job is submitted through the same CommandRunner as rules.json commands
(one per card, concurrency cap, persisted queue), under a built-in rule that
``CommandRunner.restore`` always knows about.
"""
from __future__ import annotations

import logging
import os
import sys
from typing import Any, Literal

from kanban_store import Store
from kanban_ui.automation import rules as rules_mod

log = logging.getLogger("kanban.review")

REVIEW_KEY = "builtin:review"
AUTO_KEY = "builtin:review-auto"
REVIEW_MAX_RUNS = 3


def _board_url() -> str:
    host = os.environ.get("KANBAN_HOST") or "127.0.0.1"
    port = os.environ.get("KANBAN_PORT") or "7777"
    return f"http://{host}:{port}"


def review_rule() -> dict[str, Any]:
    return {
        "id": REVIEW_KEY,
        "name": "review",
        "trigger": {"type": "manual"},
        "action": {
            "type": "run_command",
            "cmd": sys.executable,
            "args": ["-m", "kanban_ui.review", "{task_id}", "{mode}"],
            "env": {"KANBAN_URL": _board_url()},
            "log_file": rules_mod._default_log_file("review"),
            "max_concurrent": int(os.environ.get("KANBAN_REVIEW_MAX_CONCURRENT") or 1),
            "max_runs": REVIEW_MAX_RUNS,
        },
    }


def pr_url_for(store: Store, task: Any) -> str | None:
    status = store.get_agent_status(task.id)
    if status is not None and status.pr_url:
        return status.pr_url
    for link in task.links:
        if link.get("type") == "pr":
            return link["value"]
    return None


def review_refusal(store: Store, task: Any) -> str | None:
    if task.archived_at:
        return "card is archived"
    if task.status != "testing":
        return f"card must be in testing (is {task.status})"
    if not pr_url_for(store, task):
        return "card has no PR (agent status or pr link)"
    cmds = rules_mod._commands
    if (REVIEW_KEY, task.id) in cmds._running or cmds._is_queued(REVIEW_KEY, task.id):
        return "a review is already queued or running for this card"
    return None


def submit_review(store: Store, task: Any, mode: Literal["button", "auto"]) -> str:
    rule = review_rule()
    ctx = {"task_id": task.id, "mode": mode,
           "project_id": task.project_id, "title": task.title}
    return rules_mod._submit_command(store, task.id, rule["action"], ctx, rule)


def maybe_auto_review(store: Store, task_id: str) -> str | None:
    """Submit an ``auto`` review when the project opted in and CI is green.

    Fires at most once per stay in Testing (anchored on ``moved_at``). Must run
    on the event loop (it starts the job). Never raises. ``moved_at`` has
    1-second resolution, so leaving and re-entering Testing within the same
    second counts as the same stay.
    """
    try:
        task = store.get_task(task_id, history_limit=0)
        if task is None or task.status != "testing" or task.archived_at:
            return None
        project = store.get_project(task.project_id)
        if project is None or not project.auto_merge:
            return None
        if rules_mod._status.get("paused"):
            return None
        status = store.get_agent_status(task.id)
        if status is None or status.ci != "success" or not pr_url_for(store, task):
            return None
        if review_refusal(store, task) is not None:
            return None
        if store.rule_last_fired(AUTO_KEY, task.id, task.moved_at):
            return None
        result = submit_review(store, task, "auto")
        store.record_rule_firing(AUTO_KEY, task.id, task.moved_at)
        return result
    except Exception:  # noqa: BLE001 — a trigger must never break its caller
        log.exception("auto review failed for %s", task_id)
        return None
