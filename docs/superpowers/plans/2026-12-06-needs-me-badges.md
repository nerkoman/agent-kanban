# "Needs me" badges Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** show, per project and in total, how many workers wait on the human.

**Architecture:** `Store.list_projects` adds a `needs_me` count per project, so `/api/projects` carries it for free. The UI reads it in `loadProjects` (already polled every 10 s) and draws a sidebar badge, a count on the "Needs me" chip and a tab-title total.

**Tech Stack:** Python 3 / SQLite / FastAPI, vanilla JS + CSS, pytest.

**Spec:** `docs/superpowers/specs/2026-12-06-needs-me-badges-design.md`

## Global Constraints

- "Needs me" = agent status `state IN ('question','approval')`, task `archived_at IS NULL`, status `updated_at` no older than 300 s (same 5 min stale rule as `STALE_MS` in app.js).
- Field name on each project: `needs_me` (int, default 0).
- Badge text: `❓N`, shown only when N > 0. Tab title: `(T) Kanban — <project name>` when T > 0, else `Kanban — <project name>`. T sums `needs_me` over non-archived projects.
- No new endpoint, no new dependency, no schema change.
- Commits as Gekkotron: `git -c user.name=Gekkotron -c user.email=60887050+Gekkotron@users.noreply.github.com commit …`.

## Review Focus

- A stale question (sync stopped) must not count anywhere, including the chip filter.
- An archived card with a leftover question must not count.
- Approval counts the same as question.
- Archived projects get no badge and stay out of the tab total.
- Switching projects updates the chip count right away, not after the next poll.

---

### Task 1: `needs_me` on projects

**Files:** Modify `kanban_store/store.py` (`Project`, `list_projects`); Test `tests/test_store.py`, `tests/test_api.py`.

**Interfaces:** Produces `Project.needs_me: int = 0`, `NEEDS_ME_STALE_SECONDS = 300` (module constant in store.py), and `needs_me` on every project in `GET /api/projects`.

- [ ] Step 1: Write failing tests in `tests/test_store.py` (Agent status section). Projects "proj" (from fixture) and a second one "other".
  - `test_needs_me_counts_question_and_approval`: in "proj", one card each with state question, approval, idle, working; in "other", one question. Expect `needs_me` 2 for "proj" and 1 for "other".
  - `test_needs_me_skips_stale`: a question whose `updated_at` is set to 10 minutes ago (direct `UPDATE task_agent_status SET updated_at=?` through `store._conn`) gives 0. One set to 4 minutes ago gives 1.
  - `test_needs_me_skips_archived_cards`: a question on a card that is then archived gives 0.
  - In `tests/test_api.py`: `test_projects_carry_needs_me`: PUT a question status on a card via `/api/tasks/{id}/agent-status`, then `GET /api/projects` has `needs_me == 1` on that project and an int (0 is fine) on every project.
- [ ] Step 2: Run `uv run pytest tests/test_store.py tests/test_api.py -q`; the new tests fail.
- [ ] Step 3: Implement. One extra grouped query in `list_projects`, under the same lock: join `task_agent_status` to `tasks` on task id, filter by the Global Constraints rule, `GROUP BY project_id`. Cutoff = `(now - 300 s)` in the same ISO format `_now()` writes, compared as a string.
- [ ] Step 4: Run the whole suite with `uv run pytest -q`. Everything passes.
- [ ] Step 5: Commit `feat(projects): needs_me count per project`.

### Task 2: badges, chip count, tab title

**Files:** Modify `kanban_ui/static/app.js`, `kanban_ui/static/styles.css`, `CHANGELOG.md`.

**Interfaces:** Consumes `needs_me` from `/api/projects` (Task 1).

- [ ] Step 1: Sidebar: `projectEl` appends `<span class="proj__needs" title="N worker(s) waiting on you">❓N</span>` after `.proj__count` when `p.needs_me > 0`. Style it as a small orange pill, using the colour of the existing question chip on cards.
- [ ] Step 2: Chip: write `updateNeedsMe()`, called at the end of `loadProjects()`, at the end of `render(board)`, and wherever the sidebar is re-rendered after a project switch. It sets the `[data-filter="needs-me"]` chip's content to `Needs me` plus `<span class="filter-chip__count">❓N</span>` when the current project's `needs_me` is above 0, and sets `document.title` per the Global Constraints. Move the title out of `render()` into this function so the two don't fight.
- [ ] Step 3: The needs-me filter predicate also skips stale statuses: add `&& !agentStale(t.agent)`.
- [ ] Step 4: Manual check. Start the board on a throwaway DB: `KANBAN_DB=$(mktemp -d)/t.db KANBAN_PORT=7799 uv run python -m kanban_ui`. Check the module for the real port variable, and never use port 7777. Create two projects and a card in each, then PUT question statuses with curl. In the HTML from `/` plus `/api/projects`, confirm `needs_me` and that the JS raises no error, by loading `app.js` in `node --check`. Stop the server.
- [ ] Step 5: Add a CHANGELOG line under Unreleased. Commit `feat(ui): needs-me badges, chip count and tab total`.
