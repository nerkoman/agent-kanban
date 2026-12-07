"""Pure decision core of the review runner: no subprocess, git, gh or network."""
import posixpath
import re
from dataclasses import dataclass, field
from typing import Literal

VERDICT_SCHEMA: dict = {
    "type": "object",
    "required": ["findings"],
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["severity", "file", "summary"],
                "properties": {
                    "severity": {"enum": ["important", "nit"]},
                    "file": {"type": "string"},
                    "line": {"type": ["integer", "null"]},
                    "summary": {"type": "string"},
                },
            },
        }
    },
}

SENSITIVE_PATTERNS = [
    "**/migrations/**", "*migration*", ".github/**", "*.lock", "package-lock.json",
    "pnpm-lock.yaml", "uv.lock", "Cargo.lock", "Podfile.lock", "gradle/libs.versions.toml",
    ".env*", "*secret*", "*.pem", "*.key",
]

_USAGE_LIMIT = re.compile(
    r"usage limit reached|hit your [a-z0-9 -]*limit|limit will reset"
    r"|\brate[ _]limit(ed)?[ _](error|exceeded)\b|\btoo many requests\b|\boverloaded_error\b",
    re.IGNORECASE,
)


@dataclass
class Finding:
    severity: str
    file: str
    line: int | None
    summary: str


@dataclass
class Verdict:
    ok: bool
    findings: list[Finding] = field(default_factory=list)
    error: str | None = None


def review_prompt(pr_url: str, pr_number: int) -> str:
    return (
        f"Review pull request {pr_url} for correctness bugs before it is merged. "
        "The PR head is checked out in the current directory; read the diff with "
        f"`gh pr diff {pr_number}` and read the surrounding code as needed. "
        "Look for real defects: logic errors, broken edge cases, crashes, races, data loss, "
        "security problems, and violations of the repo's CLAUDE.md rules. "
        "Verify each finding against the code before reporting it. "
        "Report every finding in the structured output: severity 'important' for a bug that "
        "must be fixed before merge, 'nit' for anything else (style, minor cleanups). "
        "An empty findings list means the PR is clean. "
        "Do not edit any file and do not post anything to GitHub."
    )


def ci_state(checks: list[dict]) -> Literal["pending", "success", "failure", "none"]:
    if not checks:
        return "none"
    buckets = {c.get("bucket") for c in checks}
    if buckets & {"fail", "cancel"}:
        return "failure"
    # Fail closed: only an explicit pass/skipping counts; anything unknown is pending.
    return "success" if buckets <= {"pass", "skipping"} else "pending"


def parse_verdict(claude_json: dict) -> Verdict:
    err = str(claude_json.get("result") or "")[:300] or "no structured_output"
    if claude_json.get("is_error"):
        return Verdict(False, [], err)
    out = claude_json.get("structured_output")
    raw = out.get("findings") if isinstance(out, dict) else None
    if not isinstance(raw, list):
        return Verdict(False, [], err)
    findings = []
    for item in raw:
        if not (
            isinstance(item, dict)
            and item.get("severity") in ("important", "nit")
            and isinstance(item.get("file"), str)
            and isinstance(item.get("summary"), str)
        ):
            return Verdict(False, [], err)
        line = item.get("line")
        findings.append(Finding(item["severity"], item["file"],
                                line if isinstance(line, int) and not isinstance(line, bool) else None, item["summary"]))
    return Verdict(True, findings, None)


def blocking(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if f.severity == "important"]


def _glob_re(pattern: str) -> re.Pattern:
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += ".*"
            i += 1
        elif pattern[i] == "?":
            out += "."
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out + r"\Z")


_SENSITIVE_RES = [_glob_re(p) for p in SENSITIVE_PATTERNS]


def sensitive(paths: list[str]) -> list[str]:
    return [
        p for p in paths
        if any(r.match(p) or r.match(posixpath.basename(p)) for r in _SENSITIVE_RES)
    ]


def is_usage_limit(text: str) -> bool:
    return bool(_USAGE_LIMIT.search(text))


def findings_comment(round_no: int, findings: list[Finding]) -> str:
    head = f"🔍 review round {round_no}"
    if not findings:
        return f"{head}: clean"
    lines = [
        f"[{f.severity}] {f.file}{':' + str(f.line) if f.line is not None else ''} — {f.summary}"
        for f in findings
    ]
    return "\n".join([head + ":", *lines])
