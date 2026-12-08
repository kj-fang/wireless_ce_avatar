"""
One scheduled Handsfree round on the server (run it from Task Scheduler).

    python tools/handsfree_server_run.py --owners-file C:\\path\\owners.txt

0. --schedule-check: if the Beacon page schedules the rounds on this server,
   stop here (exit 4) before any Chrome is opened.
1. --sso-check: does Salesforce + esft sign-in work unattended? (the saved
   --sso-login profile if there is one, else the Windows account)
2. If not, --sso-refresh once: a visible Chrome retries the saved profile
   with nobody typing. If that fails too, a person must fix the sign-in.
3. One scan of the owners' new cases / new customer comments (--once).

A run that fails before its round starts (2 sign-in, 3 owners file) is also
recorded in the server's status record on the share (cli --report-failure),
so the other PCs do not go on reading the last round that worked as "OK".

Each run writes <avatarfiles_dir>/logs/handsfree_server/<timestamp>.log and
overwrites last_status.txt there (a skipped run, exit 4, writes
last_skipped.txt instead: it ran no round and must not count as CLI
activity). Logs older than 30 days are deleted.
Exit code: 0 ok, 1 scan failed, 2 sign-in failed, 3 bad owners file,
4 skipped because the Beacon page schedules the rounds on this server.

Alternative: the Beacon page itself schedules the rounds when the app runs
as the Handsfree server (tools/handsfree_start.py --server, i.e. app.py
--handsfree-role server) — every setting in "Start automatic analysis" and
the live panel are then available. One scheduler per server: while that
in-app schedule is ON for this machine, the round here is skipped (exit 4,
status "SKIPPED …"), and the page warns when this script also wrote
last_status.txt in the last 24 hours. Disable the Task
Scheduler job for this script when the page takes over (both use the same
saved Chrome sign-in profile, and the rounds would otherwise run twice).
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LOG_RETENTION_DAYS = 30


def _log_dir() -> Path:
    # Same Downloads lookup as utils.helpers.init_download_dir (avatarfiles_dir).
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                        r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders") as key:
        downloads = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")[0]
    return Path(downloads) / "IntelAvatar_files" / "logs" / "handsfree_server"


def _prune(log_dir: Path) -> None:
    cutoff = time.time() - LOG_RETENTION_DAYS * 86400
    for old in log_dir.glob("*.log"):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass


def _note(log, text: str) -> None:
    log.write(f"\n=== {datetime.now():%Y-%m-%d %H:%M:%S} {text} ===\n".encode("utf-8"))
    log.flush()


def _cli(log, *args: str) -> int:
    _note(log, "cli " + " ".join(args))
    return subprocess.run([sys.executable, "-m", "services.handsfree.cli", *args],
                          cwd=REPO, stdout=log, stderr=subprocess.STDOUT).returncode


_SKIPPED = (4, "SKIPPED - the Beacon page schedules the rounds on this server; "
               "disable this scheduled task while that is ON")


_NOT_THE_SERVER = (5, "SKIPPED - another machine is the registered Beacon server; disable this "
                      "scheduled task here, or run 'python -m services.handsfree.cli "
                      "--claim-server' to make this machine the server")


def _shared_failure(code: int, status: str) -> str:
    """What the other PCs are told about a run that failed before its round
    started, "" for a run with nothing to tell: one that ran its round (the
    round records itself), and one that stepped aside on purpose (exit 4, 5).
    The server's log is not theirs to read, so the text says what to do."""
    if code == 2:
        return ("Salesforce/esft sign-in did not complete on the server "
                "(a person must run --sso-login there)")
    if code == 3:
        return status
    return ""


def _round(owners_file: Path, log) -> tuple[int, str]:
    # Ask FIRST, before any Chrome starts: the sign-in check below opens the
    # saved SSO Chrome profile, which the in-app scheduler of the Beacon page
    # uses too. A lock inside one process cannot keep two processes apart, so
    # an overlapping round would fail with "profile in use" instead of being
    # skipped. --schedule-check only reads the shared settings.
    rc = _cli(log, "--schedule-check")
    if rc == 3:          # services.handsfree.cli.EXIT_SCHEDULED_IN_APP
        return _SKIPPED
    if rc == 5:          # services.handsfree.cli.EXIT_NOT_THE_SERVER
        return _NOT_THE_SERVER
    if rc != 0:
        return 1, f"shared settings unreadable - round not started (cli exit {rc})"
    if _cli(log, "--sso-check") != 0:
        if _cli(log, "--sso-refresh") != 0:
            return 2, ("SIGN-IN FAILED - Salesforce/esft sign-in did not complete; "
                       "see the log (a saved-profile machine needs --sso-login)")
    rc = _cli(log, "--owners-file", str(owners_file), "--once")
    if rc == 3:          # switched on between the check above and the round
        return _SKIPPED
    return (0, "OK") if rc == 0 else (1, f"scan failed (cli exit {rc})")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One scheduled Handsfree round on the server.")
    parser.add_argument("--owners-file", type=Path, required=True,
                        help="UTF-8 text file with one IPS Owner.Name per line.")
    args = parser.parse_args(argv)

    log_dir = _log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    _prune(log_dir)
    started = datetime.now()
    log_path = log_dir / f"{started:%Y%m%d_%H%M%S}.log"
    owners_file = args.owners_file.resolve()

    with open(log_path, "ab") as log:
        if not owners_file.is_file():
            code, status = 3, f"owners file not found: {owners_file}"
        else:
            code, status = _round(owners_file, log)
        shared = _shared_failure(code, status)
        if shared:
            # (it checks the role itself: nothing is written on a machine
            # that is not the server, or whose rounds the Beacon page runs)
            _cli(log, "--report-failure", shared)
        _note(log, f"finished: {status}")

    _record(log_dir, started, code, status, log_path)
    print(f"{status} (log: {log_path})")
    return code


def _record(log_dir: Path, started: datetime, code: int, status: str, log_path: Path) -> Path:
    """Write the one-line result of this run and return the file written.

    last_status.txt is the CLI-ACTIVITY marker: the Beacon page reads it
    (scheduler.cli_last_run) and, while it is younger than 24 hours, warns
    that both schedulers ran. A run that
    was skipped because the page schedules the rounds (exit 4) ran no round,
    so it must not refresh that marker. The skip is recorded in
    last_skipped.txt (and in the run's log) instead."""
    name = "last_skipped.txt" if code == _SKIPPED[0] else "last_status.txt"
    target = log_dir / name
    target.write_text(f"{started:%Y-%m-%d %H:%M} {status}\nlog: {log_path}\n", encoding="utf-8")
    return target


if __name__ == "__main__":
    raise SystemExit(main())
