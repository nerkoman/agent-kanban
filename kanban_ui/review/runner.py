"""Review runner: green CI, headless review, at most 2 fix rounds, then merge or block.

All branching lives here; the adapters (adapters.py) only run commands. The merge gate
fails closed: anything unexpected ends as a card comment or Blocked, never a merge.
"""
from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path

from kanban_ui.review import core
from kanban_ui.review.adapters import (  # noqa: F401 — re-exported for callers and tests
    Board,
    Claude,
    ClaudeTimeout,
    ClaudeUnavailable,
    Gh,
    Git,
    MERGE_METHODS,
)

log = logging.getLogger("kanban.review.runner")

POLL_SEC = 30
CI_DEADLINE_SEC = 30 * 60
RERUN_GRACE_SEC = 120
RUN_DEADLINE_SEC = 2 * 3600
MAX_FIX_ROUNDS = 2
STALE_POLLS = 6
_PUSH_RACE = re.compile(r"non-fast-forward|fetch first|rejected|stale info", re.IGNORECASE)
_PR_URL = re.compile(r"https://github\.com/([^/]+)/([^/]+)/pull/(\d+)/?")


class RealClock:
    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class _Exit(Exception):
    def __init__(self, code: int):
        self.code = code


class _Block(Exception):
    def __init__(self, reason: str):
        self.reason = reason


def _pr_url(card: dict) -> str | None:
    agent = card.get("agent") or {}
    if agent.get("pr_url"):
        return agent["pr_url"]
    for link in card.get("links") or []:
        if link.get("type") == "pr":
            return link["value"]
    return None


def _findings_text(findings: list[core.Finding]) -> str:
    return "\n".join(core.findings_comment(0, findings).splitlines()[1:])


class _Run:
    def __init__(self, task_id, mode, board, gh, git, claude, clock, run_dir):
        self.task_id, self.mode = task_id, mode
        self.board, self.gh, self.git, self.claude, self.clock = board, gh, git, claude, clock
        self.run_dir = run_dir
        self.method = "merge"
        self.started = clock.now()
        self.rounds = self.reviews = 0
        self.head_moves = self.push_rejections = 0
        self.reran: set[str] = set()
        self.had_checks = False
        self.url = ""
        self.head = ""
        self.repo_path = ""
        self.project_id = ""
        self.wt = None

    # --- small helpers ---------------------------------------------------

    def say(self, text: str) -> None:
        self.board.comment(self.task_id, text)

    def _check_deadline(self) -> None:
        if self.clock.now() - self.started > RUN_DEADLINE_SEC:
            raise _Block("review: run exceeded 2 h")

    def _fresh_pr(self) -> dict:
        pr = self.gh.pr(self.url)
        if pr["state"] != "OPEN":
            self.say(f"review: PR #{pr['number']} is {pr['state']}, nothing to do")
            raise _Exit(0)
        if pr.get("isDraft"):
            self.say(f"review: PR #{pr['number']} is a draft, nothing to do")
            raise _Exit(0)
        return pr

    def _auto_enabled(self) -> bool:
        return bool((self.board.project(self.project_id) or {}).get("auto_merge"))

    def _check_card(self) -> dict:
        card = self.board.task(self.task_id)
        if card["status"] != "testing" or card.get("archived_at"):
            self.say("review: card left Testing, stopping")
            raise _Exit(0)
        return card

    def _usage_limit_check(self, out: dict) -> None:
        failed = out.get("_rc", 0) != 0 or out.get("is_error")
        text = f"{out.get('result') or ''} {out.get('_stderr') or ''}"
        if failed and core.is_usage_limit(text):
            self.say("review: Claude usage limit reached, click Review & merge to retry")
            raise _Exit(75)

    # --- phases ----------------------------------------------------------

    def start(self) -> None:
        self.method = os.environ.get("KANBAN_MERGE_METHOD") or "merge"
        card = self.board.task(self.task_id)
        if card["status"] != "testing" or card.get("archived_at"):
            self.say(f"review: card is {card['status']}"
                     f"{' (archived)' if card.get('archived_at') else ''}, not Testing")
            raise _Exit(0)
        url = _pr_url(card)
        if not url:
            self.say("review: card has no PR")
            raise _Exit(0)
        m = _PR_URL.fullmatch(url)
        user = self.gh.user
        if not m or m.group(1).lower() != user.lower():
            repo = f"{m.group(1)}/{m.group(2)}" if m else url
            self.say(f"review: refused, {repo} is not owned by {user}")
            raise _Exit(0)
        self.project_id = card["project_id"]
        if self.mode == "auto" and not self._auto_enabled():
            self.say("review: auto-merge was turned off, not merging")
            raise _Exit(0)
        self.url = url
        pr = self._fresh_pr()
        path = (self.board.project(card["project_id"]) or {}).get("path")
        if not path:
            raise _Block("review: project has no local path")
        if self.method not in MERGE_METHODS:
            raise _Block(f"review: invalid KANBAN_MERGE_METHOD {self.method!r}")
        self.repo_path, self.head = path, pr["headRefName"]
        try:
            self.wt = self.git.checkout(path, self.head)
        except Exception as e:
            raise _Block(f"review: could not check out the PR branch: {str(e)[:300]}") from e

    def _wait_ci(self) -> tuple[str, list[dict]]:
        deadline = self.clock.now() + CI_DEADLINE_SEC
        grace_until = None
        while True:
            self._check_deadline()
            pr = self._fresh_pr()
            sha = self.git.head_sha(self.wt)
            if pr["headRefOid"] != sha:
                self.git.refresh(self.wt, self.head)  # someone pushed meanwhile
                state, checks = "pending", []
            else:
                checks = self.gh.checks(self.url)
                state = core.ci_state(checks)
                if checks:
                    self.had_checks = True
                elif self.had_checks:
                    state = "pending"  # checks not registered yet after a push
            if state == "failure":
                if sha not in self.reran:
                    self.reran.add(sha)
                    self.gh.rerun_failed(self.url)
                    grace_until = self.clock.now() + RERUN_GRACE_SEC
                    self.clock.sleep(POLL_SEC)
                    continue
                if grace_until is not None and self.clock.now() < grace_until:
                    self.clock.sleep(POLL_SEC)
                    continue
                return "failure", checks
            if state in ("success", "none"):
                return state, checks
            if self.clock.now() >= deadline:
                self.say("review: CI still pending after 30 min, click Review & merge to retry")
                raise _Exit(75)
            self.clock.sleep(POLL_SEC)

    def _fix_round(self, brief: str, remaining: str) -> None:
        self._check_deadline()
        if self.rounds >= MAX_FIX_ROUNDS:
            raise _Block(f"review: still not clean after {MAX_FIX_ROUNDS} fix rounds:\n{remaining}")
        self.rounds += 1
        n = self.rounds
        old = self.git.head_sha(self.wt)
        out = self.claude.fix(self.wt, brief, self.run_dir, n)
        self._usage_limit_check(out)
        new = self.git.head_sha(self.wt)
        if new == old:
            raise _Block(f"review: fix round {n} produced no commit")
        if out.get("_rc", 0) != 0 or out.get("is_error"):
            raise _Block(f"review: fix round {n} failed: {str(out.get('result') or '')[:300]}")
        subjects = self.git.subjects(self.wt, old)
        self._check_card()
        ok, msg = self.git.push(self.wt, self.head)
        if ok:
            self.say("\n".join([f"🔧 fix round {n}:", *subjects]))
        else:
            if not _PUSH_RACE.search(msg):
                raise _Block(f"review: push failed: {msg[:300]}")
            self.push_rejections += 1
            if self.push_rejections > 1:
                raise _Block(f"review: push rejected twice: {msg[:300]}")
            self.say("review: push rejected (someone pushed meanwhile); re-checking")
            self.git.refresh(self.wt, self.head)

    def _head_moved(self, why: str = "PR head kept moving while merging") -> None:
        self.head_moves += 1
        if self.head_moves > 1:
            raise _Block(f"review: {why}, not merging")
        self.git.refresh(self.wt, self.head)

    def loop(self) -> None:
        method = self.method
        while True:
            self._check_deadline()
            self._check_card()
            pr = self._fresh_pr()
            if pr.get("mergeable") == "CONFLICTING" and pr["headRefOid"] != self.git.head_sha(self.wt):
                pr = self._settle_pr(pr)
                if pr is None:
                    continue
            if pr.get("mergeable") == "CONFLICTING":
                base = pr["baseRefName"]
                self._fix_round(
                    f"This PR conflicts with {base}. Resolve the merge conflicts: merge "
                    f"origin/{base} into this checkout (git fetch origin {base}; a merge commit, "
                    "never a rebase) and resolve them.",
                    f"merge conflicts with {base}")
                continue
            state, checks = self._wait_ci()
            if state == "failure":
                text = self._ci_failure_text(checks)
                self._fix_round(f"CI is failing on this PR. Fix the failures below.\n\n{text}", text)
                continue
            reviewed = self.git.head_sha(self.wt)
            self.reviews += 1
            out = self.claude.review(self.wt, self.url, self.run_dir, self.reviews)
            self._usage_limit_check(out)
            verdict = core.parse_verdict(out)
            if not verdict.ok:
                raise _Block(f"review: could not read the review verdict: {verdict.error}")
            self.say(core.findings_comment(self.reviews, verdict.findings))
            must_fix = core.blocking(verdict.findings)
            if must_fix:
                text = _findings_text(must_fix)
                self._fix_round(
                    f"Fix these blocking review findings on this PR:\n{text}", text)
                continue
            if self._merge(reviewed, method):
                return

    def _settle_pr(self, pr: dict) -> dict | None:
        """Mergeability of a PR whose head differs from ours is stale: poll, bounded.

        Returns the refreshed PR once its head matches ours, or None after re-syncing our
        checkout to a head that moved under us."""
        sha = self.git.head_sha(self.wt)
        for _ in range(STALE_POLLS):
            self.clock.sleep(POLL_SEC)
            pr = self._fresh_pr()
            if pr["headRefOid"] == sha:
                return pr
        self.git.refresh(self.wt, self.head)
        return None

    def _ci_failure_text(self, checks: list[dict]) -> str:
        names = ", ".join(c.get("name", "?") for c in checks if c.get("bucket") in ("fail", "cancel"))
        try:
            logs = self.gh.failed_logs(self.url)
        except Exception:
            log.exception("could not fetch failed logs")
            logs = ""
        return f"Failing checks: {names}\n{logs}"[:3000]

    def _merge(self, reviewed: str, method: str) -> bool:
        """Returns True when the run is finished, False to go around the loop again."""
        self._check_deadline()
        pr = self._fresh_pr()
        if pr["headRefOid"] != reviewed:
            self._head_moved()
            return False
        checks = self.gh.checks(self.url)
        state = core.ci_state(checks)
        none_ok = self.mode != "auto" and not self.had_checks
        if state != "success" and not (state == "none" and none_ok):
            self._head_moved(f"CI is no longer green ({state}) after the review")
            return False
        if self.mode == "auto":
            files = pr.get("files") or []
            hits = core.sensitive([f["path"] for f in files])
            extra = (pr.get("changedFiles") or 0) - len(files)
            if hits or extra > 0:
                what = ", ".join(hits) if hits else f"{len(files)}+ files"
                if hits and extra > 0:
                    what += f" and {extra} more files not listed"
                elif extra > 0:
                    what = f"more files than GitHub lists ({pr['changedFiles']} changed)"
                self.say(f"🛡 reviewed and green, but it touches {what}: "
                         "needs your merge (click Review & merge)")
                return True
        if self.mode == "auto" and not self._auto_enabled():
            self.say("review: auto-merge was turned off, not merging")
            return True
        card = self.board.task(self.task_id)
        if card["status"] != "testing" or card.get("archived_at"):
            self.say("review: card left Testing, not merging")
            return True
        status, text = self.gh.merge(self.url, method, reviewed)
        if status == "head_moved":
            self._head_moved()
            return False
        if status != "ok":
            raise _Block(f"review: merge refused: {text[:400]}")
        done = f"✅ merged #{pr['number']} at {reviewed[:7]}"
        try:
            if not self.board.move(self.task_id, "done", done, "testing"):
                self.say(done)
        except Exception as e:
            log.exception("could not move the card to done")
            self.say(f"{done} (could not move the card: {e})")
        return True

    def block(self, reason: str) -> None:
        if not self.board.move(self.task_id, "blocked", reason, "testing"):
            self.say(reason)


def run(task_id: str, mode: str, *, board, gh, git, claude, clock, run_dir: Path) -> int:
    r = _Run(task_id, mode, board, gh, git, claude, clock, run_dir)
    try:
        try:
            r.start()
            r.loop()
            return 0
        except _Exit as e:
            return e.code
        except _Block as b:
            r.block(b.reason)
            return 0
        except ClaudeUnavailable as e:
            r.block(f"review: {e}")
            return 0
        except ClaudeTimeout:
            r.block("review: claude timed out")
            return 0
        except Exception as e:
            log.exception("runner crashed")
            try:
                r.say(f"review: runner crashed: {e}")
            except Exception:
                log.exception("could not report the crash")
            return 1
    finally:
        if r.wt is not None:
            try:
                git.remove(r.repo_path, r.wt)
            except Exception:
                log.exception("could not remove the checkout")
