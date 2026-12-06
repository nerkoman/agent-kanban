# Worker Status on Board Cards — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Board cards show their worker's live state, its open question and its PR's CI; the human answers a worker's question with a card comment.

**Architecture:** The board (fork `Gekkotron/agent-kanban`) gains a generic, history-free `agent status` per card (table + `PUT/DELETE /api/tasks/{id}/agent-status`, shown on the card preview and detail view). A plain Python sync script in the main-agent tooling (`~/agent-kanban/Kanban`, separate git repo) runs every 60 s from launchd: it reads worker state with `se`, CI with `gh`, pushes the status, posts new questions as comments and relays human replies with `se agent send`.

**Tech Stack:** Python 3.12 / FastAPI / SQLite / pytest (board, `uv run pytest -q`); vanilla JS + CSS (board UI); Python 3 stdlib + `unittest` (sync script, no dependencies); launchd; `se` and `gh` CLIs.

**Spec:** `docs/superpowers/specs/2026-12-06-worker-status-design.md` (read it first).

## Global Constraints

- Two repos. **Board:** `~/agent-kanban` (fork; branch `feat/worker-status`; PR to `main` of `Gekkotron/agent-kanban`; never merge). **Tooling:** `~/agent-kanban/Kanban` (its own git repo, no remote, branch `main`).
- The live board (port 7777) is served from the `~/agent-kanban` checkout. Board work happens in a **separate worktree** of the fork, never in that checkout, and tests use the throw-away DB from `tests/conftest.py`. Manual UI checks run a second server: `KANBAN_DB=<tmp>/t.db KANBAN_PORT=7788 uv run python -m kanban_ui`.
- Commits as Gekkotron: `git -c user.name=Gekkotron -c user.email=60887050+Gekkotron@users.noreply.github.com commit`, message ending `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- The board never calls `se`, `gh` or any agent tooling. Status writes never touch `task_history`, never move cards, never trigger rules/webhooks.
- Enums, verbatim: worker `state` ∈ `working | question | approval | idle | gone | unknown`; `ci` ∈ `none | pending | success | failure`. `detail` ≤ 2000 chars.
- Sync interval 60 s; a status older than 5 minutes renders "stale". Sync actor header: `X-Kanban-Actor: agent:kanban-sync`.
- Question marker, verbatim: a line starting `QUESTION FOR HUMAN:`.
- Comment texts, verbatim: `❓ Worker asks: <question>\n\nReply in a comment to answer.` · `↪ sent to the worker` · `not delivered: the worker is no longer waiting`. Relay prompt: `Answer from the human (via the board) to your question: <answer>`.
- Status is ephemeral: no export/import format exists to extend; DB file backups may include it, which is fine.
- Never Docker, never emulators.

## Review Focus

1. **A human comment written in the same minute the question is posted, or several replies in a row** → all replies present at relay time go as one answer, each comment exactly once; a comment written after delivery is never sent. (Task 5: `test_relay_joins_and_never_repeats`.)
2. **The worker resumes on its own (or the main agent answers) between the human's comment and the relay** → nothing is typed into a busy worker; the card gets `not delivered: …`. (Task 5: `test_relay_rechecks_before_send`.)
3. **The same question asked twice in a row (after an answer)** → it is posted again and can be answered again. (Task 5: `test_same_question_new_episode_posts_again`.)
4. **`se`/board/`gh` down or one card erroring** → the run logs, other cards still sync, exit code 0, nothing half-written in the memo. (Task 6: `test_one_card_error_does_not_stop_others`.)
5. **A card whose worker session is closed (normal in Testing) with a green PR** → no worker chip, PR chip `✓` stays; status deleted when the card reaches done/cancelled/archived. (Task 4 card render check; Task 5: `test_closed_card_status_deleted`.)

---

### Task 1: Baseline the tooling repo and confirm `se` behaviour (spike)

**Files:**
- Create: `~/agent-kanban/Kanban/docs/se-terminal-states.md`
- Commit: everything already in `~/agent-kanban/Kanban` (it has no commits yet)

**Interfaces:**
- Produces: the confirmed `se agents list` `state`/`phase` strings used by `SE_STATE_MAP` in Task 5.

- [ ] **Step 1:** In `~/agent-kanban/Kanban`, `git add -A && git commit` (Gekkotron identity) with message `chore: baseline kanban main-agent tooling`. Expected: one commit, `git status` clean.
- [ ] **Step 2:** From a launchd-like shell (`env -i HOME=$HOME PATH=$PATH`), run `se agents list --worktree <W> --output json` against live workers listed in `~/agent-kanban/kanban_data/*-main-agent-state.json`. Already observed: working worker → `state "working"`, `phase "running"`; finished worker → `state "idle"`, `phase "idle"`. Record any other strings seen (especially a permission prompt; trigger one only if a worker happens to be on one — do not create one).
- [ ] **Step 3:** Confirm `env -i … se agent read --worktree <W> --to id:<stable_target_id> --last 1 --output json` returns `response.targets[0].messages[-1].text`. Do **not** run `se agent send` against a real worker here.
- [ ] **Step 4:** Write the findings (strings table, read JSON path, the `id:` target prefix requirement) to `docs/se-terminal-states.md`; commit `docs: se terminal worker states`.

### Task 2: Board store — `task_agent_status`

**Files:**
- Modify: `kanban_store/schema.sql` (new table), `kanban_store/store.py` (`AgentStatus` dataclass, `_migrate_v6`, four methods, `Task.agent`, `get_task`)
- Test: `tests/test_store.py`

**Interfaces:**
- Produces (in `kanban_store/store.py`, exported from `kanban_store`):
  - `AGENT_STATES: tuple[str, ...]`, `AGENT_CI: tuple[str, ...]` (values from Global Constraints)
  - `@dataclass AgentStatus(task_id: str, state: str, detail: str | None, worktree: str | None, pr_url: str | None, pr_number: int | None, ci: str, source: str, updated_at: str)`
  - `Store.set_agent_status(task_id: str, *, state: str, detail: str | None = None, worktree: str | None = None, pr_url: str | None = None, pr_number: int | None = None, ci: str = "none", source: str) -> AgentStatus` — upsert; `KeyError` unknown task; `ValueError` bad enum or `detail` > 2000.
  - `Store.get_agent_status(task_id: str) -> AgentStatus | None`
  - `Store.agent_statuses(task_ids: list[str]) -> dict[str, AgentStatus]` (one query)
  - `Store.clear_agent_status(task_id: str) -> bool`
  - `Task.agent: dict | None = None`, filled by `get_task` (asdict of the status).

- [ ] **Step 1: Write the failing tests** in `tests/test_store.py`:
  - `test_agent_status_roundtrip`: set `state="question", detail="Q?", ci="pending", pr_number=93, source="agent:kanban-sync"` on a new task → `get_agent_status` returns the same fields and an ISO `updated_at`; `get_task(id).agent["state"] == "question"`.
  - `test_agent_status_upsert_and_clear`: second `set_agent_status` replaces all fields; `clear_agent_status` → `True`, then `get_agent_status` is `None`, second clear → `False`.
  - `test_agent_status_validation`: `state="busy"` → `ValueError`; `ci="red"` → `ValueError`; `detail="x"*2001` → `ValueError`; unknown task → `KeyError`.
  - `test_agent_status_not_in_history`: `history_total` unchanged after set and clear.
  - `test_agent_statuses_batch`: two tasks with status, one without → dict has exactly the two ids.
  - `test_agent_status_migration_v6`: open a `Store` on a DB, check `meta.schema_version == '6'` and the table exists; deleting the task cascades the status row away.
- [ ] **Step 2:** `uv run pytest tests/test_store.py -q -k agent_status` → FAIL (`AttributeError`/`ImportError`).
- [ ] **Step 3:** Implement. Table exactly as in the spec §1 (in `schema.sql`, `CREATE TABLE IF NOT EXISTS`); `_migrate_v6` only bumps `schema_version` to 6 (pattern of `_migrate_v4`), called from `_migrate`. Writes do not call `_insert_history`.
- [ ] **Step 4:** `uv run pytest -q` → all pass.
- [ ] **Step 5:** Commit `feat(store): per-task agent status (schema v6)`.

### Task 3: Board API — agent-status endpoints and `agent` on cards

**Files:**
- Modify: `kanban_ui/main.py` (model `AgentStatusIn(_Strict)`, two routes, `agent` in `get_board` cards), `docs/openapi.yaml` (regenerate)
- Test: `tests/test_api.py`

**Interfaces:**
- Consumes: Task 2 store methods.
- Produces (HTTP, used by Tasks 4–6):
  - `PUT /api/tasks/{id}/agent-status` body `{"state", "detail"?, "worktree"?, "pr_url"?, "pr_number"?, "ci"?}` → 200 with the stored status (dict of `AgentStatus`); 404 unknown task; 400 bad enum/length; 422 unknown field. `source` = `_actor(x_kanban_actor, x_kanban_via)`.
  - `DELETE /api/tasks/{id}/agent-status` → 200 `{"ok": true, "deleted": bool}`; 404 unknown task.
  - `GET /api/board` cards and `GET /api/tasks/{id}` carry `"agent": {…} | null`.

- [ ] **Step 1: Write the failing tests** in `tests/test_api.py`:
  - `test_agent_status_put_get_board`: PUT with header `X-Kanban-Actor: agent:kanban-sync` → 200 and `source == "agent:kanban-sync"`; the card in `GET /api/board?project_id=api` has `agent.state == "working"`; a card without status has `agent is None`.
  - `test_agent_status_errors`: unknown task → 404; `{"state": "busy"}` → 400; `{"state": "idle", "colour": 1}` → 422.
  - `test_agent_status_delete`: DELETE → `{"ok": true, "deleted": true}`, then `GET /api/tasks/{id}` has `agent is None`.
  - `test_agent_status_does_not_feed_events`: after PUT, `GET /api/tasks/{id}/history` `total` is unchanged.
- [ ] **Step 2:** `uv run pytest tests/test_api.py -q -k agent_status` → FAIL (404/405).
- [ ] **Step 3:** Implement the model, routes (no `_kick()` call) and the board field via `_store.agent_statuses([t.id for t in tasks])`.
- [ ] **Step 4:** `uv run pytest -q` → all pass; `make openapi` and confirm `docs/openapi.yaml` gains both routes.
- [ ] **Step 5:** Commit `feat(api): agent-status endpoints and card field`.

### Task 4: Board UI — chips, question line, stale, filter, Worker block

**Files:**
- Modify: `kanban_ui/static/app.js` (`cardEl`, `matchesFilters`, `openTaskModal`, new `renderWorker(agent)`), `kanban_ui/static/index.html` (filter chip, Worker field), `kanban_ui/static/styles.css`

**Interfaces:**
- Consumes: `t.agent` from Task 3.

- [ ] **Step 1:** In `cardEl`, after the existing chips: a worker chip for `working ⚙ / question ❓ / approval ✋ / idle 💤 / unknown ?` (none for `gone`), class `chip--agent chip--agent-<state>`, title `"<state> · <worktree> · updated <localTime>"`; a PR chip `#<pr_number> ⏳|✓|✗` (nothing for ci `none`) that opens `pr_url` in a new tab without opening the modal (`stopPropagation`). When `state == "question"`, a `<div class="card__question">` with the first line of `detail` (escaped, CSS one-line ellipsis). Add `is-stale` to both chips when `Date.now() - updated_at > 5 min`, title suffix `· stale: sync not running?`.
- [ ] **Step 2:** `styles.css`: `question` and `approval` chips loud (filled, high contrast, follow `.chip--running`'s pattern with an amber/red hue); `.is-stale { opacity: .45 }`; `.card__question` small italic, one line.
- [ ] **Step 3:** `index.html`: filter chip `<button class="filter-chip" data-filter="needs-me" title="A worker waits on you">Needs me</button>` next to `Agents`; in `matchesFilters`, `needs-me` keeps only cards with `agent.state` in `question|approval`.
- [ ] **Step 4:** `index.html`: a `<div class="field" id="m-worker-field" hidden><label>Worker</label><div id="m-worker"></div></div>` right above the History field. `renderWorker(agent)` (called from `openTaskModal`) hides it for `null`; else shows state, worktree, `updated` time, PR link + CI, the full `detail` in a `<pre>` for `question`, and the hint `Reply in a comment below to answer.` (question) / `Open the worker's tab in super.engineering to approve.` (approval) / `Worker session closed.` (gone).
- [ ] **Step 5: Verify by hand** on a second server (Global Constraints): create a project and four tasks via the API, PUT statuses `question` (detail `"QUESTION FOR HUMAN: Keep 1.234 as 1234?"`, `pr_number 9`, `ci "pending"`), `approval`, `gone` + `ci "success"`, and one with `updated_at` aged (PUT, then edit the row's `updated_at` with `sqlite3` to 10 minutes ago). Expected: chips/question line as specified, `gone` card shows only `#9 ✓`, stale chips dimmed, `Needs me` leaves exactly two cards, modal Worker block per state. Screenshot each for the PR.
- [ ] **Step 6:** `uv run pytest -q` still green; commit `feat(ui): worker status chips, question line, Needs me filter`.
- [ ] **Step 7:** Push `feat/worker-status` with `GH_TOKEN=$(gh auth token --user Gekkotron)`, open PR to `main` of `Gekkotron/agent-kanban` (body: summary, screenshots, ends with `🤖 Generated with [Claude Code](https://claude.com/claude-code)`), watch `gh pr checks --watch` until green. Never merge.

### Task 5: Sync core — pure decision logic (tooling repo)

**Files:**
- Create: `~/agent-kanban/Kanban/kanban_sync.py` (pure functions + `plan_card`; no I/O)
- Test: `~/agent-kanban/Kanban/tests/test_kanban_sync.py` (`unittest`; run `cd ~/agent-kanban/Kanban && python3 -m unittest discover -s tests -v`)

**Interfaces:**
- Consumes: Task 1's strings; the HTTP contract of Task 3.
- Produces (module `kanban_sync`):
  - `MARKER = "QUESTION FOR HUMAN:"`; `SE_STATE_MAP: dict[str, str]` (`{"working": "working", "idle": "idle"}` + Task 1 findings; any unmapped state containing `approv` or `permission` → `approval`)
  - `extract_question(text: str | None) -> str | None` — text from the last line starting with `MARKER` (marker stripped) to the end, stripped; `None` if absent.
  - `worker_state(agent: dict | None, last_text: str | None) -> str` — `None` agent → `gone`; idle + question → `question`; mapped otherwise; else `unknown`.
  - `ci_state(checks: list[dict] | None) -> str` — from `gh pr view --json statusCheckRollup` items (`conclusion`/`state`/`status`): any FAILURE/ERROR/CANCELLED/TIMED_OUT → `failure`; any pending/queued/in-progress → `pending`; non-empty all success/skipped/neutral → `success`; empty/None → `none`.
  - `@dataclass Snapshot(card_id: str, card_status: str, archived: bool, worktree: str, state: str, question: str | None, pr_url: str | None, pr_number: int | None, ci: str, history: list[dict])` — `history` rows as `GET /api/tasks/{id}/history` returns them (`id, ts, actor, action, comment`).
  - `@dataclass Actions(put: dict | None, delete: bool, comments: list[str], send: str | None, notify: str | None, memo: dict)`
  - `plan_card(snap: Snapshot, memo: dict, now: str) -> Actions` — the whole per-card decision; `memo` is this card's entry of `sync-state.json`: `{"pushed": str|None, "q_key": str|None, "q_at": str|None, "relayed": list[int], "delivered": bool, "last_state": str|None}`. Returns the new memo in `Actions.memo`; never mutates its input.
  - `relay_text(snap: Snapshot, memo: dict) -> tuple[str | None, list[int]]` — joined answer + the history ids it uses.

Rules `plan_card` encodes (from the spec §2 and §4):
- Card `done`/`cancelled`/archived → `delete=True` if `memo["pushed"]`, nothing else; memo reset.
- Status dict `{"state", "detail", "worktree", "pr_url", "pr_number", "ci"}` with `detail = question` when `question`, `worktree` = basename; `put` only when `sha1(json.dumps(status, sort_keys=True))` ≠ `memo["pushed"]`.
- Entering `question` with a new episode (`memo["q_key"]` is `None` or ≠ `sha1(question)`) → comment `❓ Worker asks: …`, `q_key`, `q_at = now`, `relayed = []`, `delivered = False`. Leaving `question` → `q_key = q_at = None`, `delivered = False`.
- In `question` and not `delivered`: `relay_text` takes rows with `action == "comment"`, `actor == "user"`, `ts > q_at`, `id ∉ relayed`, oldest first, joined with `"\n\n"`; if any → `send = "Answer from the human (via the board) to your question: " + text`; memo gets their ids and `delivered = True`. (The runner re-checks before actually sending; see Task 6.)
- `notify` = `"<card>: worker asks a question"` / `"<card>: worker needs approval"` when `state` enters `question`/`approval` (≠ `memo["last_state"]`); `last_state = state`.

- [ ] **Step 1: Write the failing tests:**
  - `test_extract_question`: `"Done.\nQUESTION FOR HUMAN: Keep 1.234?\nA) yes\nB) no"` → `"Keep 1.234?\nA) yes\nB) no"`; no marker → `None`; `None` → `None`.
  - `test_worker_state`: `(None, None)` → `gone`; `({"state":"idle"}, "…QUESTION FOR HUMAN: x")` → `question`; `({"state":"idle"}, "done")` → `idle`; `({"state":"working"}, None)` → `working`; `({"state":"awaiting_approval"}, None)` → `approval`; `({"state":"zzz"}, None)` → `unknown`.
  - `test_ci_state`: `[]` → `none`; `[{"conclusion":"SUCCESS"},{"conclusion":"SKIPPED"}]` → `success`; `[{"status":"IN_PROGRESS"}]` → `pending`; `[{"conclusion":"SUCCESS"},{"conclusion":"FAILURE"}]` → `failure`; `[{"state":"PENDING"}]` (status-context form) → `pending`.
  - `test_put_only_on_change`: same snapshot twice with the returned memo → second `Actions.put is None`.
  - `test_new_question_posts_comment_once`: first call → one comment starting `❓ Worker asks: `; second identical call → no comment.
  - `test_relay_joins_and_never_repeats` *(Review Focus 1)*: two `user` comments after `q_at` + one `move` row + one `claude:x` comment → `send` contains both user texts in order and nothing else; feeding the returned memo plus a third user comment → `send is None`.
  - `test_same_question_new_episode_posts_again` *(Review Focus 3)*: question → working → same question again → a second `❓` comment and relay possible again.
  - `test_closed_card_status_deleted` *(Review Focus 5)*: pushed status + card `done` → `delete=True`, no put; `gone` + `ci success` on a `testing` card → put with `state "gone"`, `ci "success"`.
  - `test_notify_on_entering_only`: `working→question` notifies once; staying in `question` does not.
- [ ] **Step 2:** Run → FAIL (`ModuleNotFoundError`).
- [ ] **Step 3:** Implement `kanban_sync.py` (stdlib only).
- [ ] **Step 4:** Run → all pass.
- [ ] **Step 5:** Commit `feat(sync): worker status decision core`.

### Task 6: Sync runner, launchd job, installer

**Files:**
- Create: `~/agent-kanban/Kanban/bin/kanban-sync` (executable; imports `kanban_sync` from `..`), `~/agent-kanban/Kanban/launchd/com.gekkotron.kanban-sync.plist`
- Modify: `~/agent-kanban/Kanban/kanban_sync.py` (I/O adapters + `run_once`), `~/agent-kanban/Kanban/scripts/install.sh`, `~/agent-kanban/Kanban/README.md`
- Test: `~/agent-kanban/Kanban/tests/test_kanban_sync.py`

**Interfaces:**
- Consumes: Task 5 (`plan_card`, `Snapshot`, `Actions`, `extract_question`, `worker_state`, `ci_state`); config `board`, `state_dir` from `config.json`; state files `<state_dir>/*-main-agent-state.json` (entries with `worktree`; `target` optional).
- Produces:
  - Adapters with these methods (fakes in tests): `Board.task(id) -> dict`, `Board.history(id) -> list[dict]` (newest 100), `Board.put_status(id, status: dict)`, `Board.delete_status(id)`, `Board.comment(id, text)`; `Se.agent(worktree, target: str | None) -> dict | None` (match `stable_target_id`; without `target`, the single `provider_key == "claude"` agent), `Se.last_text(worktree, target_id) -> str | None`, `Se.send(worktree, target_id, text) -> bool`; `Gh.pr(url) -> tuple[int, list[dict]] | None`, `Gh.pr_for_branch(worktree, branch) -> str | None`.
  - `run_once(cfg: dict, board, se, gh, memo_path: str, now: str, notify=callable) -> int` — returns number of cards processed; always returns (never raises).
  - All `se` calls via `~/.super.engineering/bin/se` with `--output json`, timeout 20 s; `gh` with `GH_TOKEN=$(gh auth token --user Gekkotron)`.

- [ ] **Step 1: Write the failing tests** with fake adapters:
  - `test_relay_rechecks_before_send` *(Review Focus 2)*: `plan_card` yields `send`, but the fake `Se` reports `working` on the re-check → `Se.send` not called, card gets `not delivered: the worker is no longer waiting`, memo keeps the ids as relayed. Same with idle but a different last question → same result. Re-check passes → `Se.send` called once and comment `↪ sent to the worker`.
  - `test_one_card_error_does_not_stop_others` *(Review Focus 4)*: fake `Board.task` raises for the first card → the second card still gets its PUT; `run_once` returns; memo for the failed card unchanged on disk.
  - `test_pr_source_order`: entry `pr` wins; else card link `type == "pr"`; else `Gh.pr_for_branch(worktree, entry["branch"])`.
  - `test_memo_written_atomically`: memo file is replaced via temp file + `os.replace` (assert no partial file after a fake crash between cards).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement adapters (urllib for the board, `subprocess.run` for `se`/`gh`), `run_once` (per card: build `Snapshot` → `plan_card` → re-check + send → apply put/delete/comments → notify via `osascript -e 'display notification …'` → save memo), and `bin/kanban-sync` (lock dir `${TMPDIR:-/tmp}/kanban-sync.lock` with 10-minute stale break, log `~/Library/Logs/agent-kanban/kanban-sync.log`, board/`se` unreachable → log + exit 0, `DRY_RUN=1` prints actions and changes nothing). Memo path `<state_dir>/sync-state.json`.
- [ ] **Step 4:** Run tests → all pass. Then `DRY_RUN=1 bin/kanban-sync` against the live board: expected one planned PUT per tracked card not done/cancelled (e.g. T-189 `working`, T-176 `working`, T-183/T-184 `idle` or `gone` with their PRs `✓`), no comments or sends.
- [ ] **Step 5:** Plist `com.gekkotron.kanban-sync` = copy of `com.gekkotron.kanban-main.plist` with `bin/kanban-sync`, `StartInterval` 60, logs `kanban-sync.out.log`. `install.sh` installs both jobs (loop over the two names). README: one paragraph on the sync job and the marker.
- [ ] **Step 6:** Commit `feat(sync): runner, launchd job every 60 s`. Do **not** run `install.sh` yet (Task 8).

### Task 7: Main-agent brief — questions via the card

**Files:**
- Modify: `~/agent-kanban/Kanban/MAIN_AGENT.md`

- [ ] **Step 1:** In "Worker brief", insert as step 1b, verbatim: "When you need a decision from the human, do not use the interactive question tool. End your turn with a final message whose last part starts with a line `QUESTION FOR HUMAN:` followed by the question (and the options, if any). The answer arrives as your next message."
- [ ] **Step 2:** In "Each tick" step 4: product questions are not asked in this tab — the sync has put them on the card; say one line pointing at the card. When the main agent answers a factual worker question itself, it also comments `main agent answered: <answer>` on the card.
- [ ] **Step 3:** Add a line under "Clock": `bin/kanban-sync` (launchd, every 60 s) keeps card worker status and question relay; the main agent never edits `sync-state.json`.
- [ ] **Step 4:** Commit `docs(main-agent): questions go through the card`.

### Task 8: Roll out (after the human merges the board PR)

- [ ] **Step 1:** Wait for the human to merge the PR from Task 4. Then in `~/agent-kanban`: `git switch main && git pull`.
- [ ] **Step 2:** Restart the board: `launchctl kickstart -k gui/$(id -u)/com.agent-kanban.app`; `curl -s localhost:7777/api/board?project_id=hoopoe | python3 -c "…"` shows an `agent` key on cards.
- [ ] **Step 3:** `~/agent-kanban/Kanban/scripts/install.sh`; after 2 minutes `tail ~/Library/Logs/agent-kanban/kanban-sync.log` shows runs and the board shows chips on tracked cards.
- [ ] **Step 4:** End-to-end question test with the human present: ask them to pick one running worker and send it (from its tab) "End your turn with `QUESTION FOR HUMAN: reply OK to continue`". Expected within ~1 min: ❓ chip + comment on the card; the human comments `OK`; within ~1 min `↪ sent to the worker` and the worker resumes.
