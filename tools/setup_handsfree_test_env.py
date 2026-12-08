"""Create a private Handsfree test environment so a second server never touches the shared one.

    python tools/setup_handsfree_test_env.py --base D:\\handsfree_test
    python tools/setup_handsfree_test_env.py --base D:\\handsfree_test --source-config \\\\server\\share\\handsfree\\config.json

What it does:
  * creates <base>\\handsfree, <base>\\gather and <base>\\investigation (local folders);
  * writes a SAFE <base>\\handsfree\\config.json: the source config (read only) or the defaults, with posting,
    mail intake and the automatic schedule switched off and the scan narrowed to a test list view;
  * prints the environment variables to set before starting the server.

It never writes outside <base> and refuses a base that is a network path or is the real shared folder.
An existing config.json is kept unless --force is given.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TEST_LIST_VIEW = "Handsfree_replier_test_case"
MAX_CASES = 3

# Applied over the source config. Each one closes a way the test server could disturb the real setup.
SAFE_OVERRIDES = {
    "dry_run": True,                    # analyze and queue, never post
    "trial_mode": True,                 # drafts flagged trial: can never be posted
    "auto_post": False,
    "auto_post_first_response": False,
    "email_watch_enabled": False,       # the real server owns the mailbox scan
    "auto_check_enabled": False,        # start the schedule yourself from the page
    "auto_check_host": "",
    "auto_next_run_at": "",
    "auto_source": "list_view",
    "auto_list_view": TEST_LIST_VIEW,
    "auto_list_views": [TEST_LIST_VIEW],
}
# Run history of the real server means nothing to a fresh test folder.
CLEARED = ("auto_last_scan_at", "auto_last_result", "email_last_scan_at", "email_last_result")


def real_shared_folder() -> str:
    try:
        from configs.path_configs import HANDSFREE_DIR
        return str(HANDSFREE_DIR)
    except Exception:
        return ""


def check_base(base: Path, real: str = "") -> None:
    text = str(base)
    if text.startswith("\\\\"):
        raise SystemExit("The test base must be a local folder, not a network path.")
    if real and os.path.normcase(os.path.abspath(text)) == os.path.normcase(os.path.abspath(real)):
        raise SystemExit("The test base is the real shared Handsfree folder; choose another.")
    if real and os.path.normcase(os.path.abspath(real)).startswith(os.path.normcase(os.path.abspath(text)) + os.sep):
        raise SystemExit("The real shared Handsfree folder is inside the test base; choose another.")


def safe_config(source: dict | None) -> dict:
    """The source config (or the store defaults) with the safety overrides applied; the source is not changed."""
    if source is None:
        from services.handsfree.queue import HandsfreeStore
        source = dict(HandsfreeStore.DEFAULT_CONFIG)
    config = json.loads(json.dumps(source))
    for key in CLEARED:
        config.pop(key, None)
    config.update(SAFE_OVERRIDES)
    config["max_cases_per_run"] = min(int(config.get("max_cases_per_run") or MAX_CASES), MAX_CASES)
    config["auto_check_max_cases"] = min(int(config.get("auto_check_max_cases") or MAX_CASES), MAX_CASES)
    return config


def setup(base: Path, source_config: Path | None = None, force: bool = False, real: str | None = None) -> dict:
    base = Path(base)
    check_base(base, real_shared_folder() if real is None else real)
    folders = {name: base / name for name in ("handsfree", "gather", "investigation")}
    for folder in folders.values():
        folder.mkdir(parents=True, exist_ok=True)
    source = None
    if source_config is not None:
        source = json.loads(Path(source_config).read_text(encoding="utf-8"))     # read only
    target = folders["handsfree"] / "config.json"
    written = force or not target.exists()
    if written:
        target.write_text(json.dumps(safe_config(source), indent=2, ensure_ascii=False), encoding="utf-8")
    return {"folders": folders, "config": target, "config_written": written}


def environment_lines(folders: dict) -> list[str]:
    return [
        '$env:INTELAVATAR_HANDSFREE_ROLE    = "server"',
        f'$env:INTELAVATAR_HANDSFREE_DIR     = "{folders["handsfree"]}"',
        f'$env:INTELAVATAR_GATHER_DIR        = "{folders["gather"]}"',
        f'$env:INTELAVATAR_GATHER_DIR_BKUP   = "{folders["gather"]}"',
        '$env:AVATAR_INVESTIGATION_PARALLEL = "1"',
        f'$env:AVATAR_INVESTIGATION_DIR      = "{folders["investigation"]}"',
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create a private Handsfree test environment")
    parser.add_argument("--base", required=True, help="local folder to create the test environment in")
    parser.add_argument("--source-config", help="config.json to copy from (read only); default: built-in defaults")
    parser.add_argument("--force", action="store_true", help="overwrite an existing test config.json")
    args = parser.parse_args(argv)
    result = setup(Path(args.base), Path(args.source_config) if args.source_config else None, args.force)
    for name, folder in result["folders"].items():
        print(f"folder  {name:<14}{folder}")
    print(f"config  {'written' if result['config_written'] else 'kept (use --force to replace)'}: {result['config']}")
    print("\nSet these in the PowerShell that starts the server:\n")
    print("\n".join(environment_lines(result["folders"])))
    print("\nSafe settings in the test config: dry_run, trial_mode, no auto post, no mail intake, schedule off, "
          f"list view {TEST_LIST_VIEW}, at most {MAX_CASES} cases per run.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
