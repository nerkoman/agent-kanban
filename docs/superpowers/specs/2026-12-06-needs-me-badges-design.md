# "Needs me" badges — design (short)

**Why:** the "Needs me" filter only covers the project on screen. Nothing tells the human that a worker in *another* project is waiting on them, or how many are waiting.

**Goal:** see at a glance which projects have workers waiting on the human, and how many.

**Non-goals:** a separate "everything waiting on me" page; notifications.

**Approaches:**
- Chosen: per-project counts in the sidebar, the chip and the tab title, fed by one new number on `/api/projects`. No new screen, and the existing 10 s refresh already reloads projects.
- Rejected: a cross-project "Needs me" page. It needs a new view, and badges already answer "which project, how many".
- Rejected: counting in the browser from every board. That would mean N board requests every 10 s.

**Design:**
- A card *needs me* when its worker status is `question` or `approval`, the card isn't archived, and the status is under 5 minutes old (the same stale rule the cards use).
- `GET /api/projects` returns `needs_me: int` on each project.
- Sidebar: an orange `❓N` badge on each project with N > 0.
- "Needs me" chip: shows the current project's count (`Needs me ❓2`) when it is above 0. The filter itself also skips stale statuses, so the chip count and the filtered cards always agree.
- Tab title: `(T) Kanban — <project>` when T, the total across active projects, is above 0.

**Left to the builder:** badge styling in the existing palette.
