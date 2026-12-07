# Review & Merge Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A "Review & merge" action on Testing cards and a per-project Auto-merge toggle. Both run a headless Claude review → fix → merge loop and end the card in Done or Blocked.

**Architecture:** The board submits a built-in job (`builtin:review`) through its existing `CommandRunner` (locking, queue, pause, restart). The job runs `python -m kanban_ui.review <task_id> <mode>`, a runner whose decisions are pure functions (`core.py`) driven by thin adapters for `git`, `gh`, `claude` and the board's REST API (`runner.py`).

**Tech Stack:** Python 3.12, FastAPI, SQLite, vanilla JS, `gh`, `git`, `claude -p`. Tests: `uv run pytest -q`.

**Spec:** `docs/superpowers/specs/2026-12-07-review-and-merge-design.md`

## Global Constraints

- Actor on every board write from the runner: `agent:review`.
- Job key `builtin:review`; auto-fire key `builtin:review-auto` with anchor = card `moved_at`.
- `max_runs` 3 per card; `max_concurrent` from `KANBAN_REVIEW_MAX_CONCURRENT` (default 1).
- At most 2 fix rounds per run. Only `important` findings block; nits are comments.
- Timeouts: CI wait 30 min, each Claude call 30 min, whole run 2 h.
- Git identity `Gekkotron <60887050+Gekkotron@users.noreply.github.com>` (env `KANBAN_GIT_NAME` / `KANBAN_GIT_EMAIL`); `GH_TOKEN=$(gh auth token -u $KANBAN_GH_USER)`, default user `Gekkotron`. Only PRs whose repo owner == `KANBAN_GH_USER`.
- Review: a direct prompt with `--json-schema` (see Task 0 findings), NOT `/code-review` (findings lost headless).
- Merge: `gh pr merge <n> --<KANBAN_MERGE_METHOD default merge> --match-head-commit <sha>`. Never `--admin`, `--auto`, `--force`, `--delete-branch`, rebase, or pushes to the base branch.
- Exit codes: 0 done (outcome on the card), 75 temporary (usage limit, CI still pending), 1 runner could not run.
- Run folder: `$KANBAN_RUNS_DIR` (default `~/Library/Logs/agent-kanban/runs`) `/<T-id>/review-<UTC ts>/`.
- Sensitive paths (auto runs only stop before merge): `**/migrations/**`, `*migration*`, `.github/**`, `*.lock`, `package-lock.json`, `pnpm-lock.yaml`, `uv.lock`, `Cargo.lock`, `Podfile.lock`, `gradle/libs.versions.toml`, `.env*`, `*secret*`, `*.pem`, `*.key`.
- Commits as Gekkotron with `-c user.name=… -c user.email=…`, message ending `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. Card dragged out of Testing while a review runs → the runner must not merge (re-read before merge). Pinned in Task 5 `test_card_moved_before_merge_aborts`.
2. A worker pushes to the PR branch mid-run → push rejected or `--match-head-commit` refusal → re-check once, then Blocked; never merge an unreviewed head. Task 5 `test_head_moved_rechecks_once_then_blocks`.
3. Claude output that isn't a parseable verdict → treated as a failure, never as "clean". Task 4 `test_parse_verdict_garbage_is_error`, Task 5 `test_unparseable_review_blocks`.
4. Board restart with a queued or running review → resumed, not orphaned. Task 2 `test_restore_keeps_review_jobs`.
5. PR merged or closed by hand mid-run → comment only, no Done move, no error loop. Task 5 `test_pr_closed_mid_run_comments_only`.

---

### Task 0: Spike — headless `/code-review` with a structured verdict

Throwaway, no product code. Goal: settle the exact `claude -p` invocation Task 5 uses.

- [ ] **Step 1:** In a scratch clone of any `Gekkotron/*` repo with an open PR, from `env -i HOME=$HOME PATH=/usr/bin:/bin:/opt/homebrew/bin` (launchd-like), try:
  `claude -p "/code-review high <PR url>. …" --output-format json --permission-mode dontAsk --allowedTools "Bash Read Grep Glob Skill"`
  plus, if available, `--json-schema '<schema of {findings:[{severity,file,line,summary}]}>'`.
- [ ] **Step 2:** Record in this plan, under "Spike findings" below: does the skill run headless; which flag gives a reliable machine-readable verdict (structured output field vs a final fenced JSON block in `result`); exact allow-list needed; typical duration and cost.
- [ ] **Step 3:** Pick the verdict contract for `core.parse_verdict` (Task 4) from that and write it here. Commit the plan update: `git commit -m "docs(plan): review spike findings"`.

**Spike findings (2026-12-07, Nidoo-app #76, claude 2.1.337, launchd-like `env -i`):**

- **`/code-review` is unusable headless.** Under `-p` it runs as a *local command*. The output JSON has `local_command: "code_review"`, `result: "Command completed"` and `num_turns: 0`; the findings are not returned anywhere (not in `result`, not in the transcript), and `--json-schema` is ignored. It took 7.5 min and cost $3.24. **Ruling: replace `/code-review high` with a direct review prompt** (below) that uses the same rubric. The spec left "how to get a structured verdict" to the builder; the gate semantics (only `important` blocks) are unchanged.
- **The direct prompt plus `--json-schema` works.** It reviewed in 14 turns, 168 s, $2.27. The verdict is in the top-level **`structured_output`** field (`result` holds the same JSON as a string). Allowed tools: `Bash Read Grep Glob`, with no permission denials.
- **The login trap.** Without `USER`/`LOGNAME`/`TMPDIR` in the environment, claude answers `result: "Not logged in · Please run /login"` with **`is_error: false`**, rc 0 and no `structured_output`. A missing `structured_output` must therefore be an error, never "clean". The runner passes `USER`, `LOGNAME` and `TMPDIR` through (launchd sets them).
- **The `claude` binary:** `~/.local/bin/claude` (symlink into `~/.local/share/claude/versions/`). The `claude` on an interactive PATH may be a super.engineering wrapper: resolve it like `launch-claude.sh` (`CLAUDE_BIN`, then `~/.local/bin/claude`, then PATH, then the app bundle).

**Verdict contract (Task 4 `parse_verdict`, Task 5 `Claude.review`):**

- Schema passed with `--json-schema`:
  `{"type":"object","required":["findings"],"properties":{"findings":{"type":"array","items":{"type":"object","required":["severity","file","summary"],"properties":{"severity":{"enum":["important","nit"]},"file":{"type":"string"},"line":{"type":["integer","null"]},"summary":{"type":"string"}}}}}}`
- `parse_verdict(d)`: `d.get("is_error")` → error; `d.get("structured_output")` missing or not a dict, or `findings` not a list, or any item lacking `severity ∈ {important, nit}`/`file`/`summary` → error (`error` = the first 300 chars of `d.get("result")`). Otherwise `ok=True`.
- Review prompt (fill `<url>`, `<n>`): "Review pull request <url> for correctness bugs before it is merged. The PR head is checked out in the current directory; read the diff with `gh pr diff <n>` and read the surrounding code as needed. Look for real defects: logic errors, broken edge cases, crashes, races, data loss, security problems, and violations of the repo's CLAUDE.md rules. Verify each finding against the code before reporting it. Report every finding in the structured output: severity 'important' for a bug that must be fixed before merge, 'nit' for anything else (style, minor cleanups). An empty findings list means the PR is clean. Do not edit any file and do not post anything to GitHub."
- Review flags: `--output-format json --json-schema <schema> --permission-mode dontAsk --allowedTools Bash Read Grep Glob` (+ `--model $KANBAN_REVIEW_MODEL` if set). Fix flags: the same without `--json-schema`, with `--allowedTools Bash Read Edit Write Grep Glob`.
- Cost: about $2–3 and 3 min per review, so a two-round run is about $10. This is why `max_concurrent` stays 1.

---

### Task 1: Project `auto_merge` setting

**Files:**
- Modify: `kanban_store/schema.sql` (projects comment), `kanban_store/store.py` (`Project`, `_migrate`, new `_migrate_v7`, `update_project`, the SELECTs that build `Project`)
- Modify: `kanban_ui/main.py` (`ProjectUpdate`, `update_project` handler)
- Test: `tests/test_store.py`, `tests/test_api.py`

**Interfaces:**
- Produces: `Project.auto_merge: bool` (default False, in `to_public()`); `Store.update_project(..., auto_merge: bool | None = None)`; `PATCH /api/projects/{id}` body `{"auto_merge": bool}`.

- [ ] **Step 1: Failing tests**
  - `test_migration_v7_adds_auto_merge` (store): a fresh store has `schema_version == 7`; a v6 database (create with v6 schema minus the column, as the v5 test does) gains `projects.auto_merge` defaulting to 0.
  - `test_update_project_auto_merge` (store): `update_project("proj", auto_merge=True).auto_merge is True`; `get_project("proj").auto_merge is True`; `update_project("proj", name="X").auto_merge is True` (untouched).
  - `test_patch_project_auto_merge` (api): PATCH `{"auto_merge": true}` → 200 and body `auto_merge == True`; `GET /api/projects` shows it.
- [ ] **Step 2:** `uv run pytest tests/test_store.py tests/test_api.py -q -k auto_merge` → FAIL.
- [ ] **Step 3:** Implement. `_migrate_v7`: `ALTER TABLE projects ADD COLUMN auto_merge INTEGER NOT NULL DEFAULT 0` when missing, bump to 7. Stored as 0/1, exposed as bool.
- [ ] **Step 4:** Same command → PASS; full `uv run pytest -q` → PASS.
- [ ] **Step 5:** Commit `feat(projects): auto_merge setting (schema v7)`.

---

### Task 2: Built-in review job and `POST /api/tasks/{id}/review`

**Files:**
- Create: `kanban_ui/review/__init__.py`
- Modify: `kanban_ui/automation/rules.py` (`CommandRunner.restore` callers get the review rule; `RuleEngine` start passes it), `kanban_ui/main.py` (endpoint; board cards' `running` names)
- Test: `tests/test_review_api.py`

**Interfaces:**
- Consumes: `_submit_command` / `_apply_action` in `rules.py`; `Store.get_agent_status`, task links.
- Produces (in `kanban_ui/review/__init__.py`):
  - `REVIEW_KEY = "builtin:review"`
  - `review_rule() -> dict` — a rule-shaped dict `{"id": REVIEW_KEY, "name": "review", "trigger": {"type": "manual"}, "action": {"type": "run_command", "cmd": sys.executable, "args": ["-m", "kanban_ui.review", "{task_id}", "{mode}"], "env": {"KANBAN_URL": <board url>}, "log_file": "<log dir>/review.log", "max_concurrent": int(env KANBAN_REVIEW_MAX_CONCURRENT or 1), "max_runs": 3}}`
  - `pr_url_for(store, task) -> str | None` — agent status `pr_url`, else the first `pr` link.
  - `review_refusal(store, task) -> str | None` — reason string when not allowed: not in testing, archived, no PR, already queued/running.
  - `submit_review(store, task, mode: Literal["button", "auto"]) -> str` — submits via `_submit_command(store, task.id, rule["action"], {"task_id":…, "mode": mode, "project_id":…, "title":…}, rule)`.
- Endpoint: `POST /api/tasks/{id}/review` → 404 unknown card; 409 `{"detail": <refusal>}`; 200 `{"ok": true, "result": <submit description>}`.
- Board cards: `running` entries for this job read `"review"`.

- [ ] **Step 1: Failing tests** (monkeypatch `CommandRunner._start` to record jobs instead of spawning)
  - `test_review_refused_outside_testing` → 409, detail mentions `testing`.
  - `test_review_refused_without_pr` → 409, detail mentions `PR`.
  - `test_review_submits_job` (card in testing, agent status with `pr_url`) → 200; recorded job key `builtin:review`, args end with `[task_id, "button"]`.
  - `test_review_refused_when_already_running` → second POST 409.
  - `test_restore_keeps_review_jobs`: a `command_jobs` row `queued` with key `builtin:review` is resubmitted by `restore(store, rules=[])` (not listed in `orphans`).
- [ ] **Step 2:** Run `uv run pytest tests/test_review_api.py -q` → FAIL.
- [ ] **Step 3:** Implement. `restore` and the engine's queue resubmission must always see `review_rule()` in addition to `rules.json` rules (append it where `restore` is called). Board URL from the server's own host/port env (`KANBAN_HOST`/`KANBAN_PORT`, defaults `127.0.0.1:7777`).
- [ ] **Step 4:** Run → PASS; full suite PASS.
- [ ] **Step 5:** Commit `feat(review): built-in review job and endpoint`.

---

### Task 3: Auto-merge trigger

**Files:**
- Modify: `kanban_ui/review/__init__.py`, `kanban_ui/main.py` (after `put_agent_status`; after `update_project` when `auto_merge` turns on), `kanban_ui/automation/events.py` (after `task_moved` into `testing`)
- Test: `tests/test_review_api.py`

**Interfaces:**
- Produces: `maybe_auto_review(store, task_id: str) -> str | None` — submits with mode `auto` and records the firing when every spec condition holds (project `auto_merge`; card `testing`, not archived; agent status `ci == "success"` with a PR; automation not paused; no review queued/running; no `rule_firings` row `(builtin:review-auto, task, moved_at)`); returns the submit description or None.

- [ ] **Step 1: Failing tests**
  - `test_auto_fires_on_ci_success`: project auto on, card in testing, PUT agent-status `ci=success` with `pr_url` → one job, mode `auto`.
  - `test_auto_fires_once_per_stay`: second PUT with the same status → no new job; move out and back into testing → fires again.
  - `test_auto_not_when_off_paused_or_not_green`: toggle off / paused / `ci=pending` / `ci=none` → no job.
  - `test_auto_on_move_into_testing`: status already `success`, card moved in_progress → testing → job (via the event feed; use `wait_until`).
  - `test_enabling_auto_picks_up_ready_cards`: two ready Testing cards, PATCH `auto_merge: true` → two jobs.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement; failures inside `maybe_auto_review` are logged, never break the calling request.
- [ ] **Step 4:** Run → PASS; full suite PASS.
- [ ] **Step 5:** Commit `feat(review): per-project auto-merge trigger`.

---

### Task 4: Runner decision core (pure)

**Files:**
- Create: `kanban_ui/review/core.py`
- Test: `tests/test_review_core.py`

**Interfaces (produced, used by Task 5):**
- `ci_state(checks: list[dict]) -> Literal["pending", "success", "failure", "none"]` — from `gh pr checks --json name,state,bucket`: any `fail`/`cancel` bucket → failure; else any `pending` → pending; empty → none; else success.
- `@dataclass Finding(severity: str, file: str, line: int | None, summary: str)`
- `@dataclass Verdict(ok: bool, findings: list[Finding], error: str | None)`
- `parse_verdict(claude_json: dict) -> Verdict` — contract from Task 0; any missing/invalid shape → `Verdict(ok=False, findings=[], error=…)`.
- `blocking(findings) -> list[Finding]` — `severity == "important"`.
- `sensitive(paths: list[str]) -> list[str]` — matches against the Global Constraints list (`fnmatch`, `**` = any depth).
- `is_usage_limit(text: str) -> bool` — same regex as `launch-claude.sh` (usage limit reached | hit your … limit | limit will reset | rate limit error/exceeded | too many requests | overloaded_error).
- `findings_comment(round_no: int, findings) -> str` — `🔍 review round N: …` one line per finding (`[important] file:line — summary`), or `🔍 review round N: clean` .

- [ ] **Step 1: Failing tests:** `test_ci_state_*` (failure beats pending; empty → none); `test_parse_verdict_ok`, `test_parse_verdict_garbage_is_error` (non-JSON result, missing `findings`, bad severity → `ok False`); `test_blocking_ignores_nits`; `test_sensitive_matches` (`db/migrations/001.sql`, `.github/workflows/ci.yml`, `uv.lock`, `.env.local`, `certs/a.pem` match; `src/app.py`, `docs/environment.md` don't); `test_is_usage_limit` (positive phrases; a cost "$0.429" doesn't match).
- [ ] **Step 2:** `uv run pytest tests/test_review_core.py -q` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** → PASS.
- [ ] **Step 5:** Commit `feat(review): runner decision core`.

---

### Task 5: Runner loop and adapters

**Files:**
- Create: `kanban_ui/review/runner.py`, `kanban_ui/review/__main__.py`
- Test: `tests/test_review_runner.py`

**Interfaces:**
- Consumes: Task 4 functions.
- Produces:
  - `class Board` (REST, `KANBAN_URL`, actor `agent:review`): `task(id) -> dict`, `project(id) -> dict`, `comment(id, text)`, `move(id, to, comment, expected_from) -> bool`.
  - `class Gh`: `pr(url) -> dict` (fields of spec step 1 + `files`), `checks(url) -> list[dict]`, `rerun_failed(url)`, `failed_logs(url) -> str`, `merge(url, method, sha) -> tuple[bool, str]`; all with `GH_TOKEN` of `KANBAN_GH_USER`.
  - `class Git`: `checkout(repo_path, head) -> Path` (fetch + `worktree add --detach <run>/wt origin/<head>`), `head_sha(wt) -> str`, `push(wt, head) -> tuple[bool, str]` (`git push origin HEAD:<head>`), `remove(repo_path, wt)`.
  - `class Claude`: `review(wt, pr_url, run_dir, n) -> dict`, `fix(wt, findings_text, run_dir, n) -> dict` (30-min timeout each, process group killed on timeout, binary resolved like `launch-claude.sh`).
  - `run(task_id: str, mode: str, *, board, gh, git, claude, clock) -> int` — the spec's steps 1–8 including 6b; returns the exit code.
  - `__main__`: builds real adapters and the run folder, `sys.exit(run(...))`.

- [ ] **Step 1: Failing tests** — fakes for all four adapters (scripted responses, recorded calls):
  - `test_clean_review_merges_and_moves_done` (merge called with the reviewed sha; move testing→done; comments `🔍 … clean` and `✅ merged #N`).
  - `test_findings_fix_then_merge` (one fix round, push, CI green, clean, merge).
  - `test_two_rounds_then_blocked` (blocked with remaining findings; never merged).
  - `test_red_ci_reruns_once_before_fix`.
  - `test_ci_pending_timeout_exits_75`.
  - `test_auto_sensitive_paths_stop_before_merge` (mode auto + `uv.lock` → comment `🛡`, no merge, card stays); `test_button_sensitive_paths_still_merge`.
  - `test_card_moved_before_merge_aborts`.
  - `test_head_moved_rechecks_once_then_blocks` (merge refused "head commit" twice → blocked).
  - `test_policy_refusal_blocks` (merge refused for a protection reason → blocked with GitHub's message).
  - `test_foreign_owner_refused` (repo owner ≠ `KANBAN_GH_USER` → comment, exit 0, no checkout).
  - `test_pr_closed_mid_run_comments_only`.
  - `test_unparseable_review_blocks`.
  - `test_usage_limit_exits_75`.
  - `test_checkout_removed_on_every_path` (`git.remove` called after success, block, and exception).
- [ ] **Step 2:** `uv run pytest tests/test_review_runner.py -q` → FAIL.
- [ ] **Step 3:** Implement. Prompts: review = `/code-review high <pr url>` + the Task 0 verdict contract; fix = the blocking findings (or failing check names + log tails, or "merge origin/<base> and resolve conflicts"), "fix only these, run the checks that work without installing anything, commit as Gekkotron with the trailer, do not push or merge". Whole-run 2 h deadline via `clock`.
- [ ] **Step 4:** → PASS; full suite PASS.
- [ ] **Step 5:** Commit `feat(review): review-fix-merge runner`.

---

### Task 6: UI

**Files:**
- Modify: `kanban_ui/static/app.js` (`renderWorker`, card chip at the `running` span, header toggle, sidebar item), `kanban_ui/static/index.html` (toggle in the filter row), `kanban_ui/static/styles.css`

**Interfaces:** consumes `POST /api/tasks/{id}/review`, `PATCH /api/projects/{id}` `auto_merge`, `project.auto_merge`, card `running` containing `"review"`.

- [ ] **Step 1:** Worker block: `Review & merge` button when the card is in `testing` and has a PR (agent `pr_url` or a `pr` link); disabled with tooltip while `running` includes `review` or no PR. Click → POST, toast the result or the 409 detail, reload the board.
- [ ] **Step 2:** Card chip: `🔍 review` instead of `▶ agent` when `running` includes `review`.
- [ ] **Step 3:** Header `Auto-merge` switch for the current project (on/off state obvious, hover text exactly: "Testing cards with green CI are reviewed by Claude, fixed if needed, and merged."); click → PATCH, reload projects. Sidebar: `⚡` marker on projects with `auto_merge`.
- [ ] **Step 4:** Verify by hand: run the board on a temp DB (`KANBAN_DB=$(mktemp -d)/t.db uv run python -m kanban_ui`, port from `KANBAN_PORT=7790`), seed a Testing card with `PUT agent-status` (`pr_url`, `ci=success`), and check the button, the 409 toast on a second click, the chip, the toggle and the ⚡ marker, in light and dark themes. Don't toggle auto-merge on a real PR.
- [ ] **Step 5:** Commit `feat(ui): review & merge button and auto-merge toggle`.

---

### Task 7: Docs, main-agent rule, ship

**Files:**
- Modify: `README.md` (features list: one bullet), `CHANGELOG.md`, `docs/openapi.yaml` (`make openapi` if present, else regenerate the way the Makefile does)
- Modify (separate repo, no remote): `Kanban/MAIN_AGENT.md` hard rules: append "Merges happen only through the board's review feature (Review & merge button or project Auto-merge), which moves the card to Done itself."

- [ ] **Step 1:** Edit the docs; `uv run pytest -q` → PASS.
- [ ] **Step 2:** Commit board docs `docs: review & merge`; in `Kanban/`, commit `docs(main-agent): merges come from the board's review feature` (both as Gekkotron).
- [ ] **Step 3:** Restart the board (`launchctl kickstart -k gui/$(id -u)/com.agent-kanban.app`) only after the human says so; it runs live cards.
- [ ] **Step 4:** Push `feat/review-merge` with `GH_TOKEN=$(gh auth token -u Gekkotron)`, open the PR to `main`, watch CI, fix until green.
