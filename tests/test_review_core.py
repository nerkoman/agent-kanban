import json

from kanban_ui.review.core import (
    VERDICT_SCHEMA,
    Finding,
    Verdict,
    blocking,
    ci_state,
    findings_comment,
    is_usage_limit,
    parse_verdict,
    review_prompt,
    sensitive,
)


def _c(bucket):
    return {"name": "x", "state": bucket.upper(), "bucket": bucket}


def test_ci_state_failure_beats_pending():
    assert ci_state([_c("pending"), _c("fail"), _c("pass")]) == "failure"
    assert ci_state([_c("cancel"), _c("pass")]) == "failure"


def test_ci_state_pending_none_success():
    assert ci_state([_c("pass"), _c("pending")]) == "pending"
    assert ci_state([]) == "none"
    assert ci_state([_c("pass"), _c("skipping")]) == "success"


def test_ci_unknown_bucket_is_pending():
    assert ci_state([_c("pass"), _c("weird")]) == "pending"
    assert ci_state([_c("pass"), {"name": "x", "state": "?"}]) == "pending"
    assert ci_state([_c("pass"), {"name": "x", "bucket": None}]) == "pending"
    assert ci_state([_c("skipping"), _c("pass")]) == "success"


def test_parse_verdict_line_must_be_int_and_error_never_empty():
    base = {"severity": "nit", "file": "a", "summary": "s"}
    for bad_line in (True, "3", 1.5):
        v = parse_verdict(_ok([{**base, "line": bad_line}]))
        assert v.ok and v.findings[0].line is None
    assert parse_verdict({"result": "", "structured_output": None}).error == "no structured_output"
    assert parse_verdict({"is_error": True, "result": ""}).error == "no structured_output"
    assert parse_verdict({"result": None}).error == "no structured_output"


def _ok(findings):
    return {"is_error": False, "result": "{}", "structured_output": {"findings": findings}}


def test_parse_verdict_ok():
    v = parse_verdict(_ok([
        {"severity": "important", "file": "a.py", "line": 3, "summary": "bug"},
        {"severity": "nit", "file": "b.py", "line": None, "summary": "style"},
    ]))
    assert v.ok and v.error is None
    assert v.findings == [Finding("important", "a.py", 3, "bug"), Finding("nit", "b.py", None, "style")]
    assert parse_verdict(_ok([])) == Verdict(True, [], None)


def test_parse_verdict_garbage_is_error():
    bad = [
        {"result": "Not logged in · Please run /login", "is_error": False},
        {"is_error": True, "result": "boom", "structured_output": {"findings": []}},
        {"structured_output": "nope", "result": "x"},
        {"structured_output": {}, "result": "x"},
        {"structured_output": {"findings": "x"}, "result": "x"},
        _ok([{"severity": "blocker", "file": "a", "summary": "s"}]),
        _ok([{"severity": "nit", "summary": "s"}]),
        _ok([{"severity": "nit", "file": "a"}]),
        _ok(["str"]),
    ]
    for d in bad:
        v = parse_verdict(d)
        assert not v.ok and v.findings == [] and v.error is not None
    assert parse_verdict({"result": "Not logged in"}).error == "Not logged in"
    assert len(parse_verdict({"result": "x" * 500}).error) == 300


def test_blocking_ignores_nits():
    fs = [Finding("nit", "a", None, "s"), Finding("important", "b", 1, "t")]
    assert blocking(fs) == [fs[1]]


def test_sensitive_matches():
    hits = [
        "db/migrations/001.sql", "app/db/migrations/x.py", ".github/workflows/ci.yml",
        "uv.lock", "backend/yarn.lock", ".env.local", "config/.env.local", "certs/a.pem",
        "gradle/libs.versions.toml", "src/secrets_manager.py", "x/server.key",
    ]
    assert sensitive(hits + ["src/app.py", "docs/environment.md"]) == hits


def test_is_usage_limit():
    for t in ["Claude usage limit reached", "You've hit your weekly limit", "limit will reset at 5pm",
              "rate_limit_error", "Rate limit exceeded", "Too Many Requests", "overloaded_error"]:
        assert is_usage_limit(t), t
    assert not is_usage_limit("cost $0.429 total")
    assert not is_usage_limit("")


def test_findings_comment():
    assert findings_comment(2, []) == "🔍 review round 2: clean"
    out = findings_comment(1, [Finding("important", "a.py", 3, "bug"), Finding("nit", "b.py", None, "meh")])
    assert out.splitlines() == ["🔍 review round 1:", "[important] a.py:3 — bug", "[nit] b.py — meh"]


def test_schema_and_prompt():
    assert json.loads(json.dumps(VERDICT_SCHEMA)) == VERDICT_SCHEMA
    p = review_prompt("https://github.com/o/r/pull/7", 7)
    assert "https://github.com/o/r/pull/7" in p and "`gh pr diff 7`" in p
