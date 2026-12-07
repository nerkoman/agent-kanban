"""Thin adapters of the review runner: they only run commands / HTTP and return parsed data."""
from __future__ import annotations

import getpass
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from kanban_ui.review import core

log = logging.getLogger("kanban.review.runner")

CLAUDE_TIMEOUT_SEC = 30 * 60
MERGE_METHODS = ("merge", "squash")  # never rebase
_NO_CHECKS = re.compile(r"no checks reported", re.IGNORECASE)
_HEAD_MOVED = re.compile(r"head branch was modified|head commit", re.IGNORECASE)
DENIED = ("Bash(git push:*)", "Bash(gh pr merge:*)", "Bash(git rebase:*)")
_BAD_RUN = {"failure", "cancelled", "timed_out"}


class ClaudeUnavailable(RuntimeError):
    pass


class ClaudeTimeout(RuntimeError):
    def __init__(self, msg: str = "claude timed out"):
        super().__init__(msg)


def gh_user() -> str:
    return os.environ.get("KANBAN_GH_USER") or "Gekkotron"


def git_identity_env() -> dict[str, str]:
    name = os.environ.get("KANBAN_GIT_NAME") or "Gekkotron"
    email = os.environ.get("KANBAN_GIT_EMAIL") or "60887050+Gekkotron@users.noreply.github.com"
    return {"GIT_AUTHOR_NAME": name, "GIT_COMMITTER_NAME": name,
            "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_EMAIL": email}


def _run(cmd: list[str], *, cwd: str | Path | None = None, env: dict | None = None,
         timeout: int = 300) -> tuple[int, str, str]:
    p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout, check=False)
    return p.returncode, p.stdout, p.stderr


class Board:
    """The kanban REST API, acting as ``agent:review``."""

    def __init__(self, base: str | None = None):
        self.base = (base or os.environ.get("KANBAN_URL") or "http://localhost:7777").rstrip("/")

    def _req(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json", "X-Kanban-Actor": "agent:review"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read() or b"null")

    def task(self, task_id: str) -> dict:
        return self._req("GET", f"/api/tasks/{task_id}?history_limit=0")

    def project(self, project_id: str) -> dict:
        for p in self._req("GET", "/api/projects")["projects"]:
            if p["id"] == project_id:
                return p
        raise RuntimeError(f"project {project_id} not found")

    def comment(self, task_id: str, text: str) -> None:
        try:
            self._req("POST", f"/api/tasks/{task_id}/comment", {"text": text})
        except Exception:
            log.exception("could not comment on %s: %s", task_id, text)

    def move(self, task_id: str, to: str, comment: str, expected_from: str) -> bool:
        try:
            self._req("POST", f"/api/tasks/{task_id}/move",
                      {"to_status": to, "comment": comment, "expected_from": expected_from})
            return True
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500:
                log.warning("move %s %s->%s refused: %s", task_id, expected_from, to, e)
                return False
            raise


class Gh:
    def __init__(self, user: str | None = None):
        self.user = user or gh_user()
        rc, out, err = _run(["gh", "auth", "token", "-u", self.user], timeout=30)
        token = out.strip()
        if rc != 0 or not token:
            raise RuntimeError(f"no gh token for {self.user}: {err.strip()[:200]}")
        self.env = {**os.environ, "GH_TOKEN": token}

    def _gh(self, *args: str) -> tuple[int, str, str]:
        return _run(["gh", *args], env=self.env, timeout=120)

    def _must(self, *args: str) -> str:
        rc, out, err = self._gh(*args)
        if rc != 0:
            raise RuntimeError(f"gh {' '.join(args[:2])} failed: {(err or out).strip()[:300]}")
        return out

    def pr(self, url: str) -> dict:
        fields = "number,state,isDraft,headRefName,headRefOid,baseRefName,mergeable,url,files,changedFiles"
        data = json.loads(self._must("pr", "view", url, "--json", fields))
        data["files"] = [{"path": f["path"]} for f in data.get("files") or []]
        data["changedFiles"] = data.get("changedFiles") or len(data["files"])
        return data

    def checks(self, url: str) -> list[dict]:
        # gh exits non-zero while checks are pending or failing: read stdout regardless.
        rc, out, err = self._gh("pr", "checks", url, "--json", "name,state,bucket")
        try:
            data = json.loads(out)
            if isinstance(data, list):
                return data
        except ValueError:
            pass
        if _NO_CHECKS.search(out + err):
            return []
        raise RuntimeError(f"gh pr checks failed (rc={rc}): {(err or out).strip()[:300]}")

    def _runs(self, url: str, only_bad: bool = True) -> list[int]:
        pr = self.pr(url)
        repo = "/".join(url.split("/")[3:5])
        out = self._must("run", "list", "-R", repo, "--branch", pr["headRefName"],
                         "--json", "databaseId,conclusion,headSha")
        return [r["databaseId"] for r in json.loads(out)
                if r.get("headSha") == pr["headRefOid"]
                and (not only_bad or r.get("conclusion") in _BAD_RUN)]

    def rerun_failed(self, url: str) -> None:
        repo = "/".join(url.split("/")[3:5])
        for run_id in self._runs(url):
            self._gh("run", "rerun", str(run_id), "--failed", "-R", repo)

    def failed_logs(self, url: str) -> str:
        repo = "/".join(url.split("/")[3:5])
        parts = []
        for run_id in self._runs(url):
            _, out, err = self._gh("run", "view", str(run_id), "--log-failed", "-R", repo)
            parts.append((out or err)[-1500:])
        return "\n".join(parts)

    def merge(self, url: str, method: str, sha: str) -> tuple[str, str]:
        if method not in MERGE_METHODS:
            return "refused", f"invalid merge method {method!r}"
        rc, out, err = self._gh("pr", "merge", url, f"--{method}", "--match-head-commit", sha)
        text = (out + err).strip()
        if rc == 0:
            return "ok", text
        return ("head_moved" if _HEAD_MOVED.search(text) else "refused"), text


class Git:
    def __init__(self, run_dir: Path, env: dict | None = None):
        self.run_dir = Path(run_dir)
        self.env = env or {}

    def _git(self, *args: str, cwd: str | Path | None = None) -> tuple[int, str]:
        rc, out, err = _run(["git", *args], cwd=cwd, env={**os.environ, **self.env, **git_identity_env()})
        return rc, (out + err)

    def _must(self, *args: str, cwd: str | Path | None = None) -> str:
        rc, out = self._git(*args, cwd=cwd)
        if rc != 0:
            raise RuntimeError(f"git {' '.join(args[:2])} failed: {out.strip()[:300]}")
        return out

    @staticmethod
    def _refspec(head: str) -> str:
        return f"+refs/heads/{head}:refs/remotes/origin/{head}"

    def checkout(self, repo_path: str, head: str) -> Path:
        wt = self.run_dir / "wt"
        self._must("-C", repo_path, "fetch", "origin", self._refspec(head))
        self._must("-C", repo_path, "worktree", "add", "--detach", str(wt), f"origin/{head}")
        return wt

    def head_sha(self, wt: Path) -> str:
        return self._must("-C", str(wt), "rev-parse", "HEAD").strip()

    def subjects(self, wt: Path, since: str) -> list[str]:
        out = self._must("-C", str(wt), "log", "--first-parent", "--format=%s", f"{since}..HEAD")
        return [ln for ln in out.splitlines() if ln.strip()]

    def push(self, wt: Path, head: str) -> tuple[bool, str]:
        rc, out = self._git("-C", str(wt), "push", "origin", f"HEAD:{head}")
        return rc == 0, out.strip()

    def refresh(self, wt: Path, head: str) -> None:
        self._must("-C", str(wt), "fetch", "origin", self._refspec(head))
        self._must("-C", str(wt), "checkout", "--detach", f"origin/{head}")

    def remove(self, repo_path: str, wt: Path) -> None:
        self._git("-C", repo_path, "worktree", "remove", "--force", str(wt))
        self._git("-C", repo_path, "worktree", "prune")


def resolve_claude() -> str | None:
    if os.environ.get("CLAUDE_BIN"):
        return os.environ["CLAUDE_BIN"]
    local = Path.home() / ".local/bin/claude"
    if local.exists() and os.access(local, os.X_OK):
        return str(local)
    found = shutil.which("claude")
    if found:
        return found
    root = Path.home() / "Library/Application Support/Claude/claude-code"
    if root.is_dir():
        for d in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            cand = d / "claude.app/Contents/MacOS/claude"
            if cand.exists() and os.access(cand, os.X_OK):
                return str(cand)
    return None


class Claude:
    def __init__(self, gh_token_env: dict | None = None, timeout: int = CLAUDE_TIMEOUT_SEC):
        self.timeout = timeout
        env = dict(gh_token_env or os.environ)
        extra = [str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin"]
        env["PATH"] = os.pathsep.join([*extra, env.get("PATH", "")])
        env.setdefault("USER", getpass.getuser())
        env.setdefault("LOGNAME", env["USER"])
        env.setdefault("TMPDIR", tempfile.gettempdir())
        env.update(git_identity_env())
        self.env = env

    def _call(self, args: list[str], wt: Path, run_dir: Path, stem: str) -> dict:
        binary = resolve_claude()
        if not binary:
            raise ClaudeUnavailable("claude CLI not found")
        out_path, err_path = Path(run_dir) / f"{stem}.json", Path(run_dir) / f"{stem}.log"
        model = os.environ.get("KANBAN_REVIEW_MODEL")
        cmd = [binary, *args, *(["--model", model] if model else [])]
        with open(out_path, "w") as fo, open(err_path, "w") as fe:
            proc = subprocess.Popen(cmd, cwd=wt, env=self.env, stdin=subprocess.DEVNULL,
                                    stdout=fo, stderr=fe, start_new_session=True)
            try:
                rc = proc.wait(timeout=self.timeout)
            except subprocess.TimeoutExpired:
                self._kill(proc)
                raise ClaudeTimeout() from None
        raw = out_path.read_text(errors="replace")
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise TypeError("not an object")
        except (ValueError, TypeError):
            data = {"is_error": True, "result": raw[-300:] or "no output"}
        data["_rc"] = rc
        data["_stderr"] = err_path.read_text(errors="replace")[-2000:]
        return data

    @staticmethod
    def _kill(proc: subprocess.Popen) -> None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        except ProcessLookupError:
            pass

    def review(self, wt: Path, pr_url: str, run_dir: Path, n: int) -> dict:
        number = int(pr_url.rstrip("/").rsplit("/", 1)[1])
        args = ["-p", core.review_prompt(pr_url, number), "--output-format", "json",
                "--json-schema", json.dumps(core.VERDICT_SCHEMA),
                "--permission-mode", "dontAsk", "--allowedTools", "Bash", "Read", "Grep", "Glob",
                "--disallowedTools", *DENIED]
        return self._call(args, wt, run_dir, f"review-{n}")

    def fix(self, wt: Path, findings_text: str, run_dir: Path, n: int) -> dict:
        prompt = (
            f"{findings_text}\n\n"
            "Fix only these. Run the repo's checks that work without installing anything; "
            "CI after the push is the real verification. Commit your changes (git commit; the "
            "author identity is already set) with a message ending with the line "
            "`Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. "
            "Do not push, do not merge, do not rebase, do not post to GitHub."
        )
        args = ["-p", prompt, "--output-format", "json", "--permission-mode", "dontAsk",
                "--allowedTools", "Bash", "Read", "Edit", "Write", "Grep", "Glob",
                "--disallowedTools", *DENIED]
        return self._call(args, wt, run_dir, f"fix-{n}")
