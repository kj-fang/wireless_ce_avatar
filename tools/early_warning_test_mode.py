"""
Try the early warning in the browser, on this PC, without touching the team's
Handsfree.

    python tools/early_warning_test_mode.py

Starts Avatar with a Handsfree folder of its own, so "Analyze this case" runs
here instead of being sent to the Beacon server, with the early warning on.
The page shows TRIAL MODE. What is separate from normal use:

  - drafts, settings and decoded logs: <database folder>/test_mode/handsfree
  - the issue database: a fresh copy on every start, so a test never adds
    alerts or clusters to the real one
  - usage numbers: not collected

Nothing can be posted: trial mode and dry run are switched on at every start,
and a draft made in trial mode stays unpostable. IPS is only read.

Avatar runs once per PC: close the one that is running first. To go back to
normal, close this one and start Avatar as usual.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

TEST_SETTINGS = {"trial_mode": True, "dry_run": True, "early_warning": True,
                 "auto_post_first_response": False, "auto_check_enabled": False,
                 "email_watch_enabled": False}


def copy_database(source: Path, target: Path) -> int:
    """A consistent copy, also while the source is in use. Returns its issues."""
    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
        return dst.execute("SELECT COUNT(*) FROM issues").fetchone()[0]
    finally:
        src.close()
        dst.close()


def prepare(database: Path) -> tuple[dict, int]:
    """(the environment of the test Avatar, issues in the copy)."""
    folder = database.parent / "test_mode"
    count = copy_database(database, folder / "issues.db")
    env = {"INTELAVATAR_HANDSFREE_DIR": str(folder / "handsfree"),
           "INTELAVATAR_EARLY_WARNING_DB": str(folder / "issues.db"),
           "INTELAVATAR_GATHER_DIR": str(folder / "usage"),
           "INTELAVATAR_GATHER_DIR_BKUP": str(folder / "usage"),
           "INTELAVATAR_COLLECT_DEV": "0"}
    from services.handsfree.queue import HandsfreeStore
    HandsfreeStore(folder / "handsfree").save_config(dict(TEST_SETTINGS))
    return env, count


def main() -> int:
    from services.handsfree.early_warning.db import default_path
    from utils.instance_utils import check_already_running
    running = check_already_running()
    if running:
        print(f"Avatar is already running at {running['url']}. Close it first (its console "
              "window), then run this again.")
        return 1
    database = default_path()
    if not database.is_file():
        print(f"No issue database at {database}. Run 'python tools/early_warning.py collect' first.")
        return 1
    env, count = prepare(database)
    os.environ.update(env)                  # handed on to the app by handsfree_start
    print(f"Test mode: {count} known issues, drafts in {env['INTELAVATAR_HANDSFREE_DIR']}. "
          "Nothing can be posted.")
    from tools.handsfree_start import start
    return start("server")


if __name__ == "__main__":
    sys.exit(main())
