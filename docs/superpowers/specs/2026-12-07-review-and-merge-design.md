# Review & merge from the board — design

Date: 2026-12-07 · Author: Gekkotron · Status: awaiting approval

## Intent

Cards reach **Testing** with an open PR and green CI (the worker opened it; `kanban-sync`
shows `#93 ✓` on the card). Today the human then reviews and merges every PR by hand.
They want the board to do that loop: a Claude review of the PR, a fix when the review finds
something, and a merge once it's clean. They also want a per-project switch that runs this
automatically for every card that becomes ready.

## Goals

1. A **Review** button on Testing cards with a PR. It runs: wait for CI → Claude review →
   (findings → Claude fix → push → CI → review again)* → merge → card to **Done**.
2. A per-project **Auto-merge** toggle. When it's on, a Testing card whose PR CI turns green is
   reviewed and merged with no click.
3. Every step leaves a comment on the card: findings, what the fix changed, the merge.
   While a review runs, the card shows it.
4. Bounded: at most 2 fix rounds per review. Then the card goes to **Blocked** with the
   remaining findings.

## Non-goals

- Reviewing PRs that aren't linked to a card, or cards outside Testing.
- Interactive review (a visible tab). Runs are headless; the card and the run folder are the record.
- Moving `kanban-sync` or the main agent into the board (possible later, not now).
- Deleting branches or worktrees after merge (super.engineering owns those).

## Anti-goals (a failure even if it works)

- A PR merged at a commit that wasn't the one reviewed, or with red or pending CI.
- Force-pushes, pushes to the target branch, or rewritten history.
- An endless review↔fix loop burning quota.
- Two review jobs on the same card at once, or a review fighting a live worker in its worktree.
- A failure that leaves the card silently in Testing: every outcome ends as Done, Blocked, or a comment saying why.

## Constraints

- **The board is no longer kept upstream-compatible** (human's decision, 2026-12-07). The fork
  `Gekkotron/agent-kanban` stops tracking `nerkoman/agent-kanban`. The board may call `gh`,
  `git` and `claude` directly. This drops the anti-goal "board server calls `se`/`gh`" from the
  worker-status design.
- Board: Python/FastAPI + SQLite (`kanban_store/store.py`, migrations `_migrate_vN`, now at v6),
  vanilla JS UI (`kanban_ui/static/app.js`, polls `/api/board` every 10 s). Tests `uv run pytest -q`.
- Process handling already exists: `CommandRunner` in `kanban_ui/automation/rules.py` gives
  one job per (key, card), `max_concurrent` with a FIFO queue, `max_runs` (reset when a human
  moves a card out of Blocked), persistence across restarts (`command_jobs`), the ⏸ pause
  switch, and the `▶ agent` chip (`running` on board cards).
- PR/CI per card: `task_agent_status.pr_url / pr_number / ci`, pushed by `kanban-sync` every
  60 s via `PUT /api/tasks/{id}/agent-status`. Fallback: the card's `pr` link.
- Each project has `path` (the repo checkout). Workers' worktrees (super.engineering) may still
  have the PR branch checked out.
- Git/GitHub identity: commit as `Gekkotron <60887050+Gekkotron@users.noreply.github.com>`;
  push and merge with `GH_TOKEN=$(gh auth token -u Gekkotron)` (the active `gh` account is a
  work account).
- The board runs under launchd with a small PATH: resolve `claude` the way
  `examples/agent-launcher/launch-claude.sh` does (`CLAUDE_BIN`, PATH, the macOS app bundle).

## Approaches considered

- **A. The board runs the loop itself (chosen by the human).** A button or the auto trigger starts
  a review job through the board's existing `CommandRunner`. The job is a bundled runner
  that calls `claude -p`, `git` and `gh`. Fast to start, and it reuses the existing locking,
  queueing, pause and restart handling. Runs are headless.
- **B. `kanban-sync` picks up a "review requested" flag** and drives review and fix, possibly
  through the worker's live `se` session. Visible in a tab, but up to 60 s late. It turns the sync
  into an orchestrator, and by Testing the worker is usually gone anyway.
- **C. The `kanban-main` agent does it on its hourly tick.** Costs quota just to coordinate, and
  is up to an hour late.
- Within A, **first-class feature vs a generic "manual rule" in `rules.json`**: the human chose
  first-class (no upstream to stay generic for), so there's no config file to write.

## Design

### 1. Board: data and API

- **Migration v7**: `projects.auto_merge INTEGER NOT NULL DEFAULT 0`.
  `PATCH /api/projects/{id}` accepts `auto_merge` (bool); `GET /api/projects` returns it.
- **`POST /api/tasks/{id}/review`** starts a review job for the card. It refuses with 409 and a
  reason when the card isn't in `testing`, has no PR (agent status `pr_url`, else a `pr` link),
  or already has a review queued or running. Automation paused → queued, the same as other jobs.
  Returns the job state (`started` / `queued`).
- The job goes through `CommandRunner.submit` with key `builtin:review`, `max_concurrent`
  `KANBAN_REVIEW_MAX_CONCURRENT` (default 1) and `max_runs` 3 (a 4th run blocks the card;
  moving it out of Blocked resets the count, as today). The command is
  `<venv python> -m kanban_ui.review <task_id>`, logging into the run folder.
- Board cards' `running` list shows the job as `review`, so the UI can tell it apart from other jobs.

### 2. Board: auto trigger

`maybe_auto_review(task)` submits a review when **all** of these hold: the project has
`auto_merge` on; the card is in `testing` and not archived; its agent status has `ci == success`
and a PR; automation isn't paused; no review job is queued or running for it; and it hasn't
already auto-fired during this stay in Testing (a `rule_firings` row with key
`builtin:review-auto` and anchor = the card's `moved_at`).

It's called after `PUT /api/tasks/{id}/agent-status` (CI just turned green) and after any
move into `testing` (the card arrives already green). It's also called once for every Testing
card when a project's `auto_merge` is switched on, so cards that are already ready get picked up.

### 3. The runner (`kanban_ui/review/`, Python)

One run = one card, run folder `~/Library/Logs/agent-kanban/runs/<T-id>/review-<ts>/`
(`runner.log`, `review-N.json`, `fix-N.json`, `ci.log`). Actor `agent:review` on all board writes.

1. **Preflight.** The card is still in `testing`. Read the PR with
   `gh pr view --json number,state,isDraft,headRefName,headRefOid,baseRefName,mergeable,url`.
   It must be open and not a draft, and the project needs a `path`. The PR's repository owner
   must be `KANBAN_GH_USER` (default `Gekkotron`); otherwise refuse with a comment. This
   guards against ever acting on a work repo; all four current board projects are `Gekkotron/*`.
   Any failure → comment the reason and exit; the card stays put. A closed or merged PR →
   comment only.
2. **Checkout.** `git -C <project path> fetch origin`, then
   `git worktree add --detach <run>/wt origin/<head>`. Detached, so a worker worktree that has
   the branch checked out is never a conflict. The checkout is removed at the end,
   whatever happens.
3. **CI gate.** `gh pr checks --watch` with a 30-minute cap. Pending past the cap → comment
   and exit 75 (not counted against `max_runs`; the auto trigger doesn't re-fire during the same
   stay, so the human clicks Review again). Red → first re-run the failed jobs once
   (`gh run rerun --failed`) and wait again, since it may be a flake. Still red → go to a fix round
   with the failing check names and log tails as the findings (this counts as a round).
   No checks at all (`none`) → treated as green for the button; the auto trigger needs `success`.
4. **Review.** `claude -p` in the checkout, asking for `/code-review high` on the PR, with
   a machine-readable verdict: a list of findings with `severity` (`important` | `nit`),
   `file`, `line`, `summary`. **Clean = no `important` findings.** Every finding is posted as one
   card comment (`🔍 review round N: …`). Nits never block.
5. **Fix** (when not clean). `claude -p` in the checkout, given the important findings
   (or failing checks) as its brief, the same way a worker brief does: fix only those, run the
   repo's checks that work in a fresh checkout (the runner installs nothing; CI after the push
   is the real verification), commit as Gekkotron (with `Co-Authored-By` trailer). The runner, not Claude,
   pushes with `git push origin HEAD:<head>` (a normal push: never `--force`; a rejected push
   because a worker pushed meanwhile → re-fetch, comment, start over from 3 once, then
   block). Comment `🔧 fix round N: <commits, one line each>`. Then back to 3.
   A PR that isn't mergeable (conflict with base) is also fixed this way: Claude merges
   `origin/<base>` into the checkout and resolves it (a merge, never a rebase).
6. **Rounds.** Up to 2 fix rounds. Still not clean after the second → move `testing → blocked`
   (`expected_from: testing`) with the remaining findings.
6b. **Sensitive-path guard (auto runs only).** When the run was started by auto-merge (not
   the button) and the PR's diff touches a sensitive path, stop before merging: comment
   `🛡 reviewed and green, but it touches <paths>: needs your merge (click Review & merge)`
   and leave the card in Testing. Sensitive paths: database migrations (`**/migrations/**`,
   `**/*migration*`), CI (`.github/**`), lockfiles (`*.lock`, `package-lock.json`,
   `pnpm-lock.yaml`, `uv.lock`, `Cargo.lock`, `Podfile.lock`, `gradle/libs.versions.toml`),
   and env/secrets files (`.env*`, `*secret*`, `*.pem`, `*.key`). The list is a constant in the
   runner. A run started by the button always merges: the click is the human's decision.
7. **Merge.** First re-read the card: if it has left `testing` (a human dragged it away),
   abort with a comment and don't merge. Clean and CI green →
   `gh pr merge <n> --merge --match-head-commit <reviewed sha>` as Gekkotron. The
   `--match-head-commit` makes GitHub refuse if anything was pushed after the review.
   Head moved → re-run from 3 once, then block. Refused for policy reasons (branch protection,
   required approvals, merge method disabled) → Blocked with GitHub's message. Never `--admin`,
   never `--auto`. Merge method: env `KANBAN_MERGE_METHOD` (default `merge`, matching the
   history of these repos).
8. **Done.** Move `testing → done` (`expected_from: testing`) with `✅ merged #N at <sha>`.
   If a human moved the card meanwhile, only comment.

Timeouts: 30 min per Claude call, 2 h for the whole run. On timeout the process group is killed
and the card is blocked with the reason, as `launch-claude.sh` does. Usage limit hit → exit 75
with a comment.

**Claude calls** use `--permission-mode dontAsk` with an allow-list (`Bash Read Edit Write Grep
Glob`, plus the review skill), `--output-format json`, and the model from env
(`KANBAN_REVIEW_MODEL`, CLI default otherwise). `gh` calls from Claude inherit the Gekkotron
`GH_TOKEN`, but the fix prompt tells it not to push or merge: only the runner does those.

**Code layout**: decisions (CI rollup → state, verdict parsing, round logic, next step) live in pure
functions, tested without `git`/`gh`/`claude`. Thin adapters run the commands.

### 4. Board: UI

- **Card modal**: a `Review & merge` button in the Worker block, shown on Testing cards with a PR.
  Disabled with a tooltip while a review is queued or running, or when there's no PR.
  A click calls the endpoint and toasts the result (or the 409 reason).
- **Card preview**: while a review job runs, the `▶ agent` chip reads `🔍 review` instead.
- **Board header**: an `Auto-merge` toggle for the project on screen, next to the filters,
  clearly on/off. Hover text: "Testing cards with green CI are reviewed by Claude, fixed if needed, and merged."
- **Sidebar**: a small ⚡ marker on projects with auto-merge on.

### 5. Main agent and rules (`Kanban/MAIN_AGENT.md`)

- "Never merge a PR … never move a card to `uat` or `done`" stays true for the main agent and
  its workers. Add: "Merges happen only through the board's review feature (Review button or
  project auto-merge), which moves the card to Done itself." The existing reconcile step
  (`done` → `release done`) already handles those cards.

## Decided by the human

- Approach A; the board integrates the tools directly and no longer follows upstream.
- Findings → a fix starts directly, with no stop for the human.
- Merge after a clean review, with no human click.
- One auto-merge toggle per project (plus the per-card button).
- Auto-merge stops before merging PRs that touch sensitive paths (migrations, CI, lockfiles,
  env/secrets) and leaves them to the button; the button always merges.

## My calls (correct me)

- The review starts only after CI is green; red CI counts as findings for a fix round.
- `/code-review` at `high`; only `important` findings block; nits are comments.
- 2 fix rounds max, then Blocked. `max_runs` 3 per card. One review at a time board-wide by default.
- The fix runs in a detached checkout in the run folder, never in the worker's worktree.
- Merge commit (`--merge`), branch not deleted, card → Done (not UAT).
- 30-minute CI wait, 30 min per Claude call, 2 h per run.
- Only PRs on `Gekkotron`-owned repos; anything else is refused.
- Red CI gets one re-run of the failed jobs before a fix round is spent.
- A PR with no CI checks: the button treats it as green; auto-merge never fires on it.
- The fix doesn't install dependencies; CI after the push is the verification.
- The card is re-checked just before the merge; a policy refusal from GitHub blocks it, never `--admin`.

## Left to the builder

- **Spike first:** confirm that `claude -p` can run `/code-review` headless from the launchd
  environment, and how to get a structured verdict reliably (a `--json-schema` structured output,
  or a final JSON block in the result). Record the findings in the plan.
- Exact chip, toggle and button styling; where the toggle sits in the header.
- Prompt wording for review and fix.
- Tests: migration v7, the endpoint (409 cases), the auto trigger (fires once per stay; not when
  paused or off), the runner's decision functions, and UI behaviour by hand.
