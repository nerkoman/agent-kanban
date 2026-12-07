"""``python -m kanban_ui.review <task_id> <mode>`` — mode is "button" or "auto"."""
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from kanban_ui.review.adapters import Board, Claude, Gh, Git
from kanban_ui.review.runner import RealClock, run

log = logging.getLogger("kanban.review.runner")


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[2] not in ("button", "auto"):
        print("usage: python -m kanban_ui.review <task_id> <button|auto>", file=sys.stderr)
        return 1
    task_id, mode = argv[1], argv[2]
    runs = Path(os.environ.get("KANBAN_RUNS_DIR") or "~/Library/Logs/agent-kanban/runs").expanduser()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    run_dir = runs / task_id / f"review-{stamp}"
    run_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(run_dir / "runner.log"), logging.StreamHandler()])
    try:
        gh = Gh()
        return run(task_id, mode, board=Board(), gh=gh, git=Git(run_dir, gh.env),
                   claude=Claude(gh.env), clock=RealClock(), run_dir=run_dir)
    except Exception as e:
        log.exception("review runner could not run")
        try:
            Board().comment(task_id, f"review: could not start: {e}")
        except Exception:
            log.exception("could not report the failed start")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
