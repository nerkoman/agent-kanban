import io
import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from kanban_ui.review import runner
from kanban_ui.review.runner import run

URL = "https://github.com/Gekkotron/demo/pull/7"


def _c(bucket):
    return [{"name": "ci", "state": bucket.upper(), "bucket": bucket}]


def _verdict(*findings):
    return {"is_error": False, "result": "", "_rc": 0, "_stderr": "",
            "structured_output": {"findings": [
                {"severity": s, "file": f, "line": 1, "summary": m} for s, f, m in findings]}}


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


class Board:
    def __init__(self, status="testing"):
        self.card = {"id": "T-1", "status": status, "project_id": "p", "archived_at": None,
                     "links": [{"type": "pr", "value": URL}], "agent": None}
        self.comments, self.moves = [], []
        self.on_task = None
        self.auto_merge = True

    def task(self, tid):
        if self.on_task:
            self.on_task()
        return dict(self.card)

    def project(self, pid):
        return {"id": pid, "path": "/repo", "auto_merge": self.auto_merge}

    def comment(self, tid, text):
        self.comments.append(text)

    def move(self, tid, to, comment, expected_from):
        self.moves.append((to, comment, expected_from))
        if self.card["status"] != expected_from:
            return False
        self.card["status"] = to
        return True


class Gh:
    user = "Gekkotron"

    def __init__(self):
        self.pr_data = {"number": 7, "state": "OPEN", "isDraft": False, "headRefName": "feat",
                        "headRefOid": "sha0", "baseRefName": "main", "mergeable": "MERGEABLE",
                        "url": URL, "files": [{"path": "src/a.py"}]}
        self.checks_script = [_c("pass")]
        self.merge_script = [("ok", "")]
        self.calls = []
        self.merges = []
        self.reruns = 0

    def pr(self, url):
        self.calls.append("pr")
        return dict(self.pr_data)

    def checks(self, url):
        self.calls.append("checks")
        s = self.checks_script
        return s.pop(0) if len(s) > 1 else s[0]

    def rerun_failed(self, url):
        self.reruns += 1

    def failed_logs(self, url):
        return "boom log"

    def merge(self, url, method, sha):
        self.merges.append(sha)
        s = self.merge_script
        return s.pop(0) if len(s) > 1 else s[0]


class Git:
    def __init__(self, gh):
        self.gh = gh
        self.sha = "sha0"
        self.checkouts, self.removed, self.pushes, self.refreshes = [], [], [], 0
        self.push_script = [(True, "")]

    def checkout(self, repo, head):
        self.checkouts.append((repo, head))
        return Path("/wt")

    def head_sha(self, wt):
        return self.sha

    def subjects(self, wt, since):
        return ["fix: thing"]

    def push(self, wt, head):
        self.pushes.append(self.sha)
        s = self.push_script
        ok = s.pop(0) if len(s) > 1 else s[0]
        if ok[0]:
            self.gh.pr_data["headRefOid"] = self.sha
        return ok

    def refresh(self, wt, head):
        self.refreshes += 1
        self.sha = self.gh.pr_data["headRefOid"]

    def remove(self, repo, wt):
        self.removed.append(wt)


class Claude:
    def __init__(self, git):
        self.git = git
        self.review_script = [_verdict()]
        self.fix_texts = []
        self.fix_commits = True
        self.reviews = 0
        self.fix_result = {"is_error": False, "result": "", "_rc": 0, "_stderr": ""}
        self.raise_on_review = None

    def review(self, wt, url, run_dir, n):
        if self.raise_on_review:
            raise self.raise_on_review
        self.reviews += 1
        s = self.review_script
        return s.pop(0) if len(s) > 1 else s[0]

    def fix(self, wt, text, run_dir, n):
        self.fix_texts.append(text)
        if self.fix_commits:
            self.git.sha = f"fix{n}"
        return self.fix_result


class World:
    def __init__(self, status="testing"):
        self.board = Board(status)
        self.gh = Gh()
        self.git = Git(self.gh)
        self.claude = Claude(self.git)
        self.clock = Clock()

    def run(self, mode="button"):
        return run("T-1", mode, board=self.board, gh=self.gh, git=self.git,
                   claude=self.claude, clock=self.clock, run_dir=Path("/run"))

    @property
    def blocked(self):
        return [m for m in self.board.moves if m[0] == "blocked"]


@pytest.fixture
def w():
    return World()


def test_clean_review_merges_and_moves_done(w):
    assert w.run() == 0
    assert w.gh.merges == ["sha0"]
    assert w.board.moves == [("done", "✅ merged #7 at sha0", "testing")]
    assert "🔍 review round 1: clean" in w.board.comments
    assert w.git.removed == [Path("/wt")]


def test_findings_fix_then_merge(w):
    w.claude.review_script = [_verdict(("important", "a.py", "bug")), _verdict()]
    w.gh.checks_script = [_c("pass")]
    assert w.run() == 0
    assert len(w.claude.fix_texts) == 1 and "bug" in w.claude.fix_texts[0]
    assert w.git.pushes == ["fix1"]
    assert w.gh.merges == ["fix1"]
    assert any(c.startswith("🔧 fix round 1:") and "fix: thing" in c for c in w.board.comments)
    assert w.board.card["status"] == "done"


def test_nits_only_do_not_block(w):
    w.claude.review_script = [_verdict(("nit", "a.py", "style"))]
    assert w.run() == 0
    assert w.claude.fix_texts == [] and w.gh.merges == ["sha0"]


def test_two_rounds_then_blocked(w):
    w.claude.review_script = [_verdict(("important", "a.py", "still bug"))]
    assert w.run() == 0
    assert len(w.claude.fix_texts) == 2
    assert w.gh.merges == []
    (_, comment, exp), = w.blocked
    assert exp == "testing"
    assert comment.startswith("review: still not clean after 2 fix rounds:") and "still bug" in comment
    assert w.git.removed


def test_red_ci_reruns_once_before_fix(w):
    w.gh.checks_script = [_c("fail"), _c("pending"), _c("pass")]
    assert w.run() == 0
    assert w.gh.reruns == 1
    assert w.claude.fix_texts == []
    assert w.gh.merges == ["sha0"]


def test_red_ci_after_rerun_goes_to_fix(w):
    w.gh.checks_script = [_c("fail")] * 5 + [_c("pass")]
    w.claude.review_script = [_verdict()]
    assert w.run() == 0
    assert w.gh.reruns == 1
    assert len(w.claude.fix_texts) == 1
    assert "ci" in w.claude.fix_texts[0] and "boom log" in w.claude.fix_texts[0]


def test_ci_pending_timeout_exits_75(w):
    w.gh.checks_script = [_c("pending")]
    assert w.run() == 75
    assert w.gh.merges == [] and w.board.moves == []
    assert w.clock.t >= 30 * 60
    assert any(c.startswith("review: CI") for c in w.board.comments)
    assert w.git.removed


def test_ci_unknown_bucket_never_merges(w):
    w.gh.checks_script = [[{"name": "ci", "state": "???", "bucket": "weird"}]]
    assert w.run() == 75
    assert w.gh.merges == []


def test_auto_sensitive_paths_stop_before_merge(w):
    w.gh.pr_data["files"] = [{"path": "src/a.py"}, {"path": "uv.lock"}]
    assert w.run("auto") == 0
    assert w.gh.merges == [] and w.board.moves == []
    assert any(c.startswith("🛡") and "uv.lock" in c for c in w.board.comments)
    assert w.board.card["status"] == "testing"


def test_button_sensitive_paths_still_merge(w):
    w.gh.pr_data["files"] = [{"path": "uv.lock"}]
    assert w.run("button") == 0
    assert w.gh.merges == ["sha0"] and w.board.card["status"] == "done"


def test_card_moved_before_merge_aborts(w):
    orig = w.claude.review

    def review(*a):
        w.board.card["status"] = "approved"
        return orig(*a)
    w.claude.review = review
    assert w.run() == 0
    assert w.gh.merges == []
    assert "review: card left Testing, not merging" in w.board.comments
    assert w.board.moves == []


def test_head_moved_rechecks_once_then_blocks(w):
    w.gh.merge_script = [("head_moved", "head commit changed")]
    assert w.run() == 0
    assert len(w.gh.merges) == 2
    (_, comment, _), = w.blocked
    assert comment.startswith("review: ") and "head" in comment


def test_head_moved_once_then_merges(w):
    w.gh.merge_script = [("head_moved", "Head branch was modified"), ("ok", "")]
    assert w.run() == 0
    assert len(w.gh.merges) == 2 and w.board.card["status"] == "done"


def test_policy_refusal_blocks(w):
    w.gh.merge_script = [("refused", "Pull request is not mergeable: required review missing")]
    assert w.run() == 0
    (_, comment, _), = w.blocked
    assert comment.startswith("review: ") and "required review missing" in comment
    assert len(w.gh.merges) == 1


def test_foreign_owner_refused(w):
    w.board.card["links"] = [{"type": "pr", "value": "https://github.com/someone/demo/pull/7"}]
    assert w.run() == 0
    assert w.git.checkouts == [] and w.board.moves == []
    assert w.board.comments == ["review: refused, someone/demo is not owned by Gekkotron"]


def test_pr_closed_mid_run_comments_only(w):
    def close():
        w.gh.pr_data["state"] = "MERGED"
    w.claude.review = lambda *a: (close(), _verdict())[1]
    assert w.run() == 0
    assert w.gh.merges == [] and w.board.moves == []
    assert "review: PR #7 is MERGED, nothing to do" in w.board.comments
    assert w.git.removed


def test_unparseable_review_blocks(w):
    w.claude.review_script = [{"is_error": False, "result": "garbage", "_rc": 0, "_stderr": ""}]
    assert w.run() == 0
    (_, comment, _), = w.blocked
    assert comment.startswith("review: could not read the review verdict:")
    assert w.gh.merges == []


def test_usage_limit_exits_75(w):
    w.claude.review_script = [{"is_error": True, "result": "Claude usage limit reached",
                               "_rc": 1, "_stderr": ""}]
    assert w.run() == 75
    assert w.board.moves == [] and w.gh.merges == []


def test_conflicting_pr_goes_to_fix_round(w):
    w.gh.pr_data["mergeable"] = "CONFLICTING"
    orig = w.claude.fix

    def fix(wt, text, run_dir, n):
        r = orig(wt, text, run_dir, n)
        w.gh.pr_data["mergeable"] = "MERGEABLE"
        return r
    w.claude.fix = fix
    assert w.run() == 0
    assert "merge origin/main" in w.claude.fix_texts[0]
    assert w.gh.merges == ["fix1"]


def test_fix_without_commit_blocks(w):
    w.claude.review_script = [_verdict(("important", "a.py", "bug"))]
    w.claude.fix_commits = False
    assert w.run() == 0
    (_, comment, _), = w.blocked
    assert comment == "review: fix round 1 produced no commit"
    assert w.git.pushes == []


def test_push_rejected_restarts_once_then_blocks(w):
    w.claude.review_script = [_verdict(("important", "a.py", "bug"))]
    w.git.push_script = [(False, "rejected")]
    assert w.run() == 0
    (_, comment, _), = w.blocked
    assert comment.startswith("review: ")
    assert "review: push rejected (someone pushed meanwhile); re-checking" in w.board.comments
    assert w.gh.merges == []


def test_whole_run_deadline_blocks(w):
    w.claude.review = lambda *a: (setattr(w.clock, "t", 2 * 3600 + 1), _verdict(("important", "a", "b")))[1]
    assert w.run() == 0
    (_, comment, _), = w.blocked
    assert comment == "review: run exceeded 2 h"


def test_claude_missing_blocks(w):
    w.claude.raise_on_review = runner.ClaudeUnavailable("claude CLI not found")
    assert w.run() == 0
    (_, comment, _), = w.blocked
    assert comment == "review: claude CLI not found"


def test_claude_timeout_blocks(w):
    w.claude.raise_on_review = runner.ClaudeTimeout()
    assert w.run() == 0
    (_, comment, _), = w.blocked
    assert comment == "review: claude timed out"


def test_card_not_testing_is_noop():
    w = World(status="approved")
    assert w.run() == 0
    assert w.git.checkouts == [] and w.board.moves == []
    assert w.board.comments and w.board.comments[0].startswith("review: ")


def test_checkout_removed_on_every_path(w):
    # success
    w.run()
    assert len(w.git.removed) == 1
    # block
    w2 = World()
    w2.gh.merge_script = [("refused", "no")]
    w2.run()
    assert len(w2.git.removed) == 1
    # exception
    w3 = World()
    w3.claude.review = lambda *a: (_ for _ in ()).throw(RuntimeError("kaboom"))
    assert w3.run() == 1
    assert len(w3.git.removed) == 1
    assert any(c.startswith("review: runner crashed: kaboom") for c in w3.board.comments)


def test_push_failure_other_than_race_blocks(w):
    w.claude.review_script = [_verdict(("important", "a.py", "bug"))]
    w.git.push_script = [(False, "fatal: Authentication failed for https://github.com/x")]
    assert w.run() == 0
    (_, comment, _), = w.blocked
    assert comment.startswith("review: push failed: fatal: Authentication failed")
    assert not any("someone pushed" in c for c in w.board.comments)
    assert not any(c.startswith("🔧") for c in w.board.comments)


def test_auto_truncated_file_list_is_sensitive(w):
    w.gh.pr_data["files"] = [{"path": "src/a.py"}]
    w.gh.pr_data["changedFiles"] = 250
    assert w.run("auto") == 0
    assert w.gh.merges == [] and w.board.card["status"] == "testing"
    assert any(c.startswith("🛡") for c in w.board.comments)


def test_button_truncated_file_list_still_merges(w):
    w.gh.pr_data["changedFiles"] = 250
    assert w.run("button") == 0
    assert w.gh.merges == ["sha0"]


def test_ci_turns_red_during_review_no_merge(w):
    w.gh.checks_script = [_c("pass"), _c("fail")]
    assert w.run() == 0
    assert w.gh.merges == []


def test_ci_turns_pending_during_review_regates(w):
    w.gh.checks_script = [_c("pass"), _c("pending"), _c("pass")]
    assert w.run() == 0
    assert w.gh.merges == ["sha0"] and w.claude.reviews == 2


def test_head_moves_during_review_regates(w):
    n = {"i": 0}
    orig = w.claude.review

    def review(*a):
        n["i"] += 1
        if n["i"] == 1:
            w.gh.pr_data["headRefOid"] = "sha9"
        return orig(*a)
    w.claude.review = review
    assert w.run() == 0
    assert w.gh.merges == ["sha9"] and "sha0" not in w.gh.merges
    assert w.claude.reviews == 2


def test_invalid_merge_method_blocks_before_review(w, monkeypatch):
    monkeypatch.setenv("KANBAN_MERGE_METHOD", "yolo")
    assert w.run() == 0
    (_, comment, _), = w.blocked
    assert comment.startswith("review: ") and "yolo" in comment
    assert w.claude.reviews == 0 and w.gh.merges == []


def test_archived_before_merge_aborts(w):
    orig = w.claude.review

    def review(*a):
        w.board.card["archived_at"] = "2026-01-01"
        return orig(*a)
    w.claude.review = review
    assert w.run() == 0
    assert w.gh.merges == []


def test_done_move_error_after_merge_does_not_crash(w):
    def boom(*a, **k):
        raise urllib.error.URLError("down")
    w.board.move = boom
    assert w.run() == 0
    assert w.gh.merges == ["sha0"]
    assert any(c.startswith("✅ merged #7 at sha0") and "could not move the card" in c
               for c in w.board.comments)


def test_board_move_false_on_4xx_raises_on_5xx(monkeypatch):
    b = runner.Board("http://x")

    def fail(code):
        def urlopen(req, timeout=0):
            raise urllib.error.HTTPError("http://x", code, "err", {}, io.BytesIO(b""))
        return urlopen
    monkeypatch.setattr(urllib.request, "urlopen", fail(409))
    assert b.move("T-1", "done", "c", "testing") is False
    monkeypatch.setattr(urllib.request, "urlopen", fail(500))
    with pytest.raises(urllib.error.HTTPError):
        b.move("T-1", "done", "c", "testing")


def test_git_passes_gh_token_env(monkeypatch):
    from kanban_ui.review import adapters
    seen = []
    monkeypatch.setattr(adapters, "_run", lambda cmd, **kw: (seen.append(kw["env"]), (0, "", ""))[1])
    g = runner.Git(Path("/run"), {"GH_TOKEN": "tok"})
    g.push(Path("/wt"), "feat")
    assert seen[0]["GH_TOKEN"] == "tok" and seen[0]["GIT_AUTHOR_NAME"]


def test_claude_review_denies_push_and_merge(monkeypatch, tmp_path):
    c = runner.Claude({})
    seen = []
    monkeypatch.setattr(c, "_call", lambda args, wt, rd, stem: seen.append(args) or {})
    c.review(tmp_path, URL, tmp_path, 1)
    assert "--disallowedTools" in seen[0] and "Bash(gh pr merge:*)" in seen[0]


# --- adapter helpers (no real gh/git/claude) -------------------------------

def _gh_with(monkeypatch, results, seen=None):
    gh = runner.Gh.__new__(runner.Gh)
    gh.user, gh.env = "Gekkotron", {}
    it = iter(results)

    def fake(*a):
        if seen is not None:
            seen.append(a)
        return next(it)
    monkeypatch.setattr(gh, "_gh", fake, raising=False)
    return gh


def test_gh_merge_classification(monkeypatch):
    seen = []
    gh = _gh_with(monkeypatch, [
        (0, "ok", ""),
        (1, "", "X Pull request head commit does not match"),
        (1, "", "GraphQL: Head branch was modified. Review and try the merge again."),
        (1, "", "Pull request is not mergeable"),
    ], seen)
    assert gh.merge(URL, "merge", "abc")[0] == "ok"
    assert seen[0] == ("pr", "merge", URL, "--merge", "--match-head-commit", "abc")
    assert gh.merge(URL, "merge", "abc")[0] == "head_moved"
    assert gh.merge(URL, "merge", "abc")[0] == "head_moved"
    assert gh.merge(URL, "merge", "abc")[0] == "refused"
    assert gh.merge(URL, "weird", "abc")[0] == "refused"


def test_gh_checks_parses_stdout_regardless_of_rc(monkeypatch):
    gh = _gh_with(monkeypatch, [(8, json.dumps(_c("pending")), "")])
    assert gh.checks(URL) == _c("pending")
    gh = _gh_with(monkeypatch, [(1, "", "no checks reported on the 'x' branch")])
    assert gh.checks(URL) == []
    gh = _gh_with(monkeypatch, [(1, "", "network exploded")])
    with pytest.raises(RuntimeError):
        gh.checks(URL)


# --- final review fixes -----------------------------------------------------

def test_auto_off_at_start_does_not_run(w):
    w.board.auto_merge = False
    assert w.run("auto") == 0
    assert w.git.checkouts == [] and w.gh.merges == [] and w.board.moves == []
    assert "review: auto-merge was turned off, not merging" in w.board.comments


def test_auto_turned_off_before_merge(w):
    orig = w.claude.review

    def review(*a):
        w.board.auto_merge = False
        return orig(*a)
    w.claude.review = review
    assert w.run("auto") == 0
    assert w.gh.merges == [] and w.board.moves == []
    assert "review: auto-merge was turned off, not merging" in w.board.comments
    assert w.board.card["status"] == "testing"


def test_button_ignores_auto_merge_flag(w):
    w.board.auto_merge = False
    assert w.run("button") == 0
    assert w.gh.merges == ["sha0"]


def test_card_left_testing_before_fix_push_pushes_nothing(w):
    w.claude.review_script = [_verdict(("important", "a.py", "bug"))]
    orig = w.claude.fix

    def fix(*a):
        w.board.card["status"] = "approved"
        return orig(*a)
    w.claude.fix = fix
    assert w.run() == 0
    assert w.git.pushes == [] and w.gh.merges == [] and w.board.moves == []
    assert "review: card left Testing, stopping" in w.board.comments


def test_card_left_testing_stops_loop_top(w):
    w.claude.review_script = [_verdict(("important", "a.py", "bug")), _verdict()]
    orig = w.claude.fix

    def fix(*a):
        r = orig(*a)
        w.board.card["archived_at"] = "2026-01-01"
        return r
    w.claude.fix = fix
    w.run()
    # the push after the fix is already guarded; nothing else must run afterwards
    assert w.git.pushes == [] and w.gh.merges == []
    assert "review: card left Testing, stopping" in w.board.comments


def test_exit_75_comments_point_to_the_button(w):
    w.gh.checks_script = [_c("pending")]
    assert w.run() == 75
    assert any("click Review & merge to retry" in c for c in w.board.comments)
    w2 = World()
    w2.claude.review_script = [{"is_error": True, "result": "Claude usage limit reached",
                                "_rc": 1, "_stderr": ""}]
    assert w2.run() == 75
    assert any("click Review & merge to retry" in c for c in w2.board.comments)
    assert not any("will retry later" in c for c in w.board.comments + w2.board.comments)


def test_stale_conflicting_after_push_does_not_fix(w):
    w.git.sha = "sha1"
    w.gh.pr_data.update(mergeable="CONFLICTING", headRefOid="sha0")
    orig = w.clock.sleep

    def sleep(s):
        orig(s)
        w.gh.pr_data.update(mergeable="MERGEABLE", headRefOid="sha1")
    w.clock.sleep = sleep
    assert w.run() == 0
    assert w.claude.fix_texts == []
    assert w.gh.merges == ["sha1"]


def test_rebase_method_blocks_at_start(w, monkeypatch):
    monkeypatch.setenv("KANBAN_MERGE_METHOD", "rebase")
    assert w.run() == 0
    (_, comment, _), = w.blocked
    assert "rebase" in comment
    assert w.claude.reviews == 0 and w.gh.merges == []


def test_single_merge_methods_tuple():
    from kanban_ui.review import adapters
    assert adapters.MERGE_METHODS == ("merge", "squash")
    assert runner.MERGE_METHODS is adapters.MERGE_METHODS


def test_auto_requires_success_not_none_before_merge(w):
    w.gh.checks_script = [[]]
    assert w.run("auto") == 0
    assert w.gh.merges == []


def test_button_allows_none_checks_before_merge():
    w = World()
    w.gh.checks_script = [[]]
    assert w.run("button") == 0
    assert w.gh.merges == ["sha0"]


def test_checkout_failure_is_a_clean_block(w):
    def boom(repo, head):
        raise RuntimeError("git fetch failed: fatal: 'origin' does not appear to be a git repository" + "x" * 400)
    w.git.checkout = boom
    assert w.run() == 0
    (_, comment, _), = w.blocked
    assert comment.startswith("review: could not check out the PR branch: git fetch failed")
    assert len(comment) <= len("review: could not check out the PR branch: ") + 300
    assert not any("crashed" in c for c in w.board.comments)


def test_main_start_failure_comments_and_exits_1(monkeypatch, tmp_path):
    from kanban_ui.review import __main__ as m
    monkeypatch.setenv("KANBAN_RUNS_DIR", str(tmp_path))
    seen = []

    class FakeBoard:
        def comment(self, tid, text):
            seen.append((tid, text))

    def bad_gh():
        raise RuntimeError("no gh token")
    monkeypatch.setattr(m, "Gh", bad_gh)
    monkeypatch.setattr(m, "Board", FakeBoard)
    assert m.main(["x", "T-1", "button"]) == 1
    assert seen == [("T-1", "review: could not start: no gh token")]


def test_main_start_failure_swallows_comment_error(monkeypatch, tmp_path):
    from kanban_ui.review import __main__ as m
    monkeypatch.setenv("KANBAN_RUNS_DIR", str(tmp_path))

    class FakeBoard:
        def comment(self, tid, text):
            raise OSError("board down")
    monkeypatch.setattr(m, "Gh", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setattr(m, "Board", FakeBoard)
    assert m.main(["x", "T-1", "auto"]) == 1
