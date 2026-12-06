# Worker status on board cards — design

Date: 2026-12-06 · Author: Gekkotron · Status: awaiting approval

## Intent

Cards on the board are worked by agents that live outside it: the kanban main agent
(`Kanban/MAIN_AGENT.md`) gives each Approved card its own super.engineering worktree with a
Claude worker, which ends by opening a PR. Today the board shows none of that. A card in
Testing looks finished even when its worker is still fixing CI, or sits waiting on a question
nobody sees until someone opens the worktree tab.

The human wants to glance at the board and know, per card: is a worker on it, what is it
doing, is it waiting on me, and how is its PR's CI. When a worker asks a question, they want
to answer it from the card, as a comment, without opening the worktree.

## Goals

1. Each card worked by an agent shows its worker's state on the card preview, at a glance.
2. A worker's open question shows on the card (first line on the preview, full text in the
   card's detail view) and is posted as a card comment.
3. The human answers by writing a comment on the card; the answer reaches the waiting worker.
4. The PR number and its CI result show on the card.
5. Status stays fresh within about a minute, including for cards in Testing whose worker slot
   the main agent already released.

## Non-goals (v1)

- Answering tool-permission ("approval") prompts from the board. super.engineering reserves
  those for the human in the worker's tab; the card only says one is waiting.
- Chatting with a worker that is not waiting on a question (human comments at other times
  stay on the board only). Possible follow-up.
- Starting, stopping or restarting workers from the board.
- A status history: only the current status is kept.

## Anti-goals (a failure even if it works)

- The board server calls `se`, `gh` or any agent tooling. It stays a plain board that any
  external agent can push status to, so the change could go upstream.
- Status updates cost Claude quota. The feed is a plain script, no LLM.
- Status updates move cards, or flood card history (one history line per poll).
- An answer is delivered to the wrong worker, twice, or silently dropped.

## Constraints

- Board: `~/agent-kanban`, fork `Gekkotron/agent-kanban` (origin), upstream
  `nerkoman/agent-kanban`. Python/FastAPI + SQLite (`kanban_store/store.py`, migrations
  `_migrate_vN`, `schema_version` in `meta`), vanilla JS UI (`kanban_ui/static/app.js`)
  which already polls `/api/board` every 10 s. Tests: `uv run pytest -q` (CI).
- Main-agent tooling: `~/agent-kanban/Kanban` (its own git repo, no remote): `bin/kanban`
  (Python CLI, file-locked state in `~/agent-kanban/kanban_data/<slug>-main-agent-state.json`,
  each entry carries `worktree`, `target` = worker `stable_target_id`, optional `pr`),
  `bin/kanban-tick.sh` + launchd plist `com.gekkotron.kanban-main` (hourly).
- super.engineering CLI, verified from a clean `env -i` shell (as launchd runs it):
  - `se agents list --worktree W --output json` → per agent `stable_target_id`, `state`
    (e.g. `working`), `phase`. Returns `not_found` when the worktree has no live workspace.
  - `se agent read --worktree W --to id:<stable_target_id> --last 1 --output json` → last
    messages (`messages[].role/text`).
  - `se chat list` reports terminal workers as `sleeping`: **do not use it** for state.
  - Workers run as **terminal** sessions (human's choice, kept). `se` exposes structured
    `pending_question`/`se agent answer` only for chat sessions, and refuses text input to a
    terminal agent sitting on a prompt. Text reaches an idle terminal worker with
    `se agent send --worktree W --to id:<target> --prompt TEXT` (to verify from launchd in the spike).
- Board comments written from the UI are recorded with actor `user` (`_actor()` default);
  agents send `X-Kanban-Actor: claude:<who>`.
- Never Docker, never emulators (human's global rules) — irrelevant here but inherited.

## Approaches considered

- **A. Background sync script every minute (chosen by the human).** A launchd job runs a
  plain script that reads worker state (`se`) and CI (`gh`) for every tracked card, pushes a
  status to the board, posts new questions as comments and relays human replies.
  Fresh, no quota, covers released slots. Cost: one more launchd job and a sync-state file.
- **B. The main agent updates status when it wakes.** No new moving part, but costs Claude
  quota per update and is stale between wakes (CI finishing is missed).
- **C. The board calls `se`/`gh` itself.** One place, but ties the board to super.engineering,
  blocks request handling on shell calls, and makes the fork hard to keep in sync upstream.

## Design

### 1. Board (fork): a generic "agent status" per card

**Storage.** New table (migration v6):

```
task_agent_status(
  task_id     TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
  state       TEXT NOT NULL,   -- working | question | approval | idle | gone | unknown
  detail      TEXT,            -- question text, or a short note ("CI fix in progress")
  worktree    TEXT,            -- display name/path of the worker's checkout
  pr_url      TEXT, pr_number INTEGER,
  ci          TEXT,            -- none | pending | success | failure
  source      TEXT NOT NULL,   -- actor that pushed it, e.g. agent:kanban-sync
  updated_at  TEXT NOT NULL)
```

**API.**
- `PUT /api/tasks/{id}/agent-status` — upsert the whole status (validated enums; `detail`
  capped, e.g. 2000 chars). Not written to `task_history`. Does not trigger automation rules.
- `DELETE /api/tasks/{id}/agent-status` — clear it.
- `GET /api/board` cards and `GET /api/tasks/{id}` gain `agent` (the row, or `null`).
- OpenAPI regenerated (`make openapi`); MCP tools optional, not required for v1.

**Card preview** (`cardEl`): one chip for the worker state and one for PR/CI, in the existing
chip row; when `state == question`, the first line of `detail` under the title.

```
┌──────────────────────────────────────┐
│ T-183  HIGH  S   ❓ question  #93 ✓   │
│ Imports: parseFrenchAmount reads …   │
│ "Should 1.234 mean 1234 or 1.234?"   │
└──────────────────────────────────────┘
worker chip: ⚙ working · ❓ question · ✋ approval · 💤 idle · ✖ gone
PR chip:     #93 ⏳ / ✓ / ✗  (links to pr_url)
```

`question` and `approval` chips are visually loud (they need the human). A status whose
`updated_at` is older than 5 minutes is shown dimmed with a "stale" tooltip (the sync is
down). A filter `needs-me` (question or approval) joins the existing filter set.

**Card detail view**: a "Worker" block above history: state, worktree, last update, full
question text, PR link + CI, and the hint "Reply in a comment below to answer" (question) or
"Open the worker's tab in super.engineering to approve" (approval).

### 2. Sync script (`Kanban/bin/kanban-sync`, launchd every 60 s)

New launchd job `com.gekkotron.kanban-sync` (`StartInterval` 60, installed by
`scripts/install.sh`), same lock/log pattern as `kanban-tick.sh`
(`~/Library/Logs/agent-kanban/kanban-sync.log`). Own state:
`kanban_data/sync-state.json` (per card: last pushed status hash, open question key,
`question_comment_at`, ids of relayed comments).

Each run, for every entry in every `*-main-agent-state.json` that has a `worktree` and a
`target` (any owner, including legacy entries), whose card is not `done`/`cancelled`/archived:

1. **Worker state** from `se agents list --worktree W`, matched on `stable_target_id`:
   working → `working`; waiting on a permission prompt → `approval`; idle → `idle`, or
   `question` when its last assistant message (from `se agent read … --last 1`) contains a
   line starting `QUESTION FOR HUMAN:`; worktree or agent not found → `gone`; anything else
   → `unknown`. (Exact `state`/`phase` strings to be confirmed in the spike, step 0 of the plan.)
2. **Question** text = everything from the marker line to the end of that message.
3. **PR/CI**: PR URL from the state entry's `pr`, else the card's `pr` link;
   `gh pr view <url> --json number,state,statusCheckRollup` → `ci` (any failing → failure,
   any pending → pending, all passed → success, no checks → none).
4. **Push** `PUT /api/tasks/{id}/agent-status` with `X-Kanban-Actor: agent:kanban-sync`,
   only when the status changed since the last push (no churn). Cards whose worktree is gone
   and card is in `done`/`cancelled` get their status deleted.
5. **New question → comment.** When the question key (hash of its text) is new for that card,
   post `❓ Worker asks: <text>\n\nReply in a comment to answer.` and remember
   `question_comment_at`.
6. **Relay replies.** While the card's worker is in `question`, take card comments with actor
   `user` newer than `question_comment_at` and not yet relayed (oldest first; several
   comments are joined into one answer). Just before delivering, re-check that the worker is
   still idle and its last message is still the same question; then deliver with
   `se agent send --prompt "Answer from the human (via the board) to your question: <text>"`,
   comment `↪ sent to the worker` and record them. If the worker is no longer waiting,
   comment `not delivered: the worker is no longer waiting` instead. Never deliver the same
   comment twice.
7. **Notify** (my call): a macOS notification the first time a card enters `question` or
   `approval`, the way `kanban-tick.sh` notifies.

Failure handling: board or `se` unreachable → log and exit 0; one card's error never stops
the others; `gh` failures leave `ci` unchanged.

### 3. Main agent (`Kanban/MAIN_AGENT.md`)

- Worker brief gains: "When you need a decision from the human, do not use the interactive
  question tool. End your turn with a final message whose last part starts with a line
  `QUESTION FOR HUMAN:` followed by the question (and the options, if any). The answer
  arrives as your next message." Workers already running keep their old brief.

- Product questions from workers are no longer asked in the `kanban-main` tab: the sync has
  already put them on the card; the main agent says one line pointing at the card.
- When the main agent answers a factual worker question itself, it also comments the answer
  on the card (`main agent answered: …`), so the card history stays complete.

### 4. Details settled after review

- **Which cards.** The sync iterates every `kanban_data/*-main-agent-state.json` (slug = board
  project slug as `kanban projects` prints it; card ids `T-nnn` are global on the board, so the
  card id alone addresses it). Board URL comes from `Kanban/config.json` (`board`); no auth.
  The entry's own `state` is ignored: the card's board status decides tracking. Entries
  without `target` (older ones) are matched by worktree: the single Claude agent listed there.
- **Which comments count as an answer.** Only history rows with `action = 'comment'` and
  actor `user` (move comments are `action = 'move'` and never relayed), newer than
  `question_comment_at`. Dedupe identity: the `task_history` row id (the sync reads
  `GET /api/tasks/{id}/history`). All unrelayed rows present at relay time are joined, oldest
  first, into one answer. Comments written after delivery are not relayed (v1 non-goal).
  The question key is the question text hash **plus** the episode: it resets when the worker
  leaves `question`, so a repeated identical question is posted and answered again.
- **PR source.** State entry `pr`, else the card's `pr` link (`task_links`, type `pr`), else
  `gh pr list --head <branch>` when the entry has a `branch`.
- **Worker not live.** `se` reports `not_found` once the app parks or closes the workspace,
  which is normal for cards in Testing. Then the worker chip is hidden (state `gone` is shown
  only as a faint "offline" tooltip in the detail view); the PR/CI chip stays. Status is
  deleted when the card reaches `done`/`cancelled` or is archived.
- **Workers never use the interactive question tool** (a terminal menu can't be answered
  from outside); they ask with the `QUESTION FOR HUMAN:` marker and end their turn.
- **Ephemeral.** `task_agent_status` is excluded from snapshots, export/import and backups;
  the migration test covers create-on-upgrade only.

## Decided by the human

- Approach A; answers go through card comments first; status visible on the card preview.
- Workers stay terminal sessions (not chat), accepting best-effort question detection via
  the marker over chat's structured questions.
- The board is forked to `Gekkotron/agent-kanban` and changed there.

## My calls (correct me)

- A separate status table and endpoint rather than reusing `assignee`/`external_blocker`
  (keeps the board generic and the meaning of existing fields intact).
- 60 s sync interval; 5-minute staleness threshold.
- Only human (`user`) comments made after the question is posted are relayed.
- macOS notification on new question/approval.

## Left to the builder

- Exact chip styling and icons; where the Worker block sits in the modal.
- Spike first: confirm the `state`/`phase` strings in `se agents list` for working, idle and
  permission prompt on a terminal worker, and that `se agent read`/`se agent send` work from a
  launchd-like shell (`env -i`). Record the findings in the plan.
- Tests: board side in `tests/` (store, API, migration); sync script logic split so the
  mapping/relay decisions are unit-testable without `se`/`gh`.
