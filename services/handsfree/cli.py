"""Headless Beacon (handsfree replyer) runner.

Examples:
    python -m services.handsfree.cli --owner "Charles P Chu" --once
    python -m services.handsfree.cli --owner "Charles P Chu" --interval 300
    python -m services.handsfree.cli --list-view Handsfree_replier_test_case --once
    python -m services.handsfree.cli --sso-login
    python -m services.handsfree.cli --sso-check
    python -m services.handsfree.cli --sso-refresh
    python -m services.handsfree.cli --status        (any PC: is the server working?)
    python -m services.handsfree.cli --report-failure "sign-in failed"
                                                     (the scheduled wrapper: a round that could not start)

This starts the application services needed by the analysis pipeline, but it
never starts Flask, Socket.IO, a browser, or the Handsfree UI. Each owner's
new cases and open cases with new customer comments are analyzed into the
on-disk review queue. Posting remains a separate explicit
Approve operation from the UI or another trusted caller.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

# Long enough for Microsoft's redirects in a visible window, short enough for
# a scheduled run that nobody is watching.
_SSO_REFRESH_WAIT_S = 120

# Exit code of an owner / list-view round that stepped aside because the
# Beacon page schedules the rounds on this machine (see main()).
EXIT_SCHEDULED_IN_APP = 3
EXIT_NOT_THE_SERVER = 5      # --schedule-check: another machine is the registered server


def _configure_output() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Handsfree case detection and analysis without the web UI."
    )
    targets = parser.add_mutually_exclusive_group(required=True)
    targets.add_argument(
        "--owner",
        help="One IPS/Salesforce Owner.Name to monitor.",
    )
    targets.add_argument(
        "--owners-file",
        type=Path,
        help="UTF-8 text file with one Owner.Name per line; blank lines and # comments are ignored.",
    )
    targets.add_argument(
        "--case-number",
        help="Analyze one explicit case, bypassing owner/date and processed-case checks; requires --once.",
    )
    targets.add_argument(
        "--list-view",
        action="append",
        metavar="DEVELOPER_NAME",
        help="IPS case list view to scan (developer name); repeat for up to 3, their cases are combined.",
    )
    targets.add_argument(
        "--sso-login",
        action="store_true",
        help="Sign in to Salesforce once in a visible Chrome and keep the sign-in for unattended runs.",
    )
    targets.add_argument(
        "--sso-check",
        action="store_true",
        help="Verify Salesforce + esft sign-in works unattended (saved profile, else the Windows account; exit 0 = OK, 1 = failed).",
    )
    targets.add_argument(
        "--sso-refresh",
        action="store_true",
        help="Retry the saved sign-in in a visible Chrome without anyone typing (exit 0 = OK, 1 = a person must run --sso-login).",
    )
    targets.add_argument(
        "--schedule-check",
        action="store_true",
        help="Only read the shared settings: exit 3 when the Beacon page schedules the rounds on this machine, exit 5 when another machine is the registered Beacon server (a CLI round must then not start, not even its sign-in check), else 0.",
    )
    targets.add_argument(
        "--claim-server",
        action="store_true",
        help="Make THIS machine the one Beacon server (shared setting server_host), taking the role over from the machine that holds it; an in-app schedule that is ON on that machine is switched off. Stop Beacon on the old server first.",
    )
    targets.add_argument(
        "--report-failure",
        metavar="REASON",
        help="Record in the server's shared status record that a scheduled round could not start (its sign-in check failed, its owners file is gone), so every PC sees it instead of the round before it. Only on the registered Beacon server, and not while the Beacon page schedules the rounds there (exit 5 / 3, nothing written).",
    )
    targets.add_argument(
        "--status",
        action="store_true",
        help="Is the Beacon server working? Reads the share only and works on any PC: the registered server, when it was last seen, what it is doing, its last round and the next one. Exit 0 = OK, 1 = needs a look or down.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=300,
        help="Seconds between checks in daemon mode (default: 300).",
    )
    parser.add_argument(
        "--max-cases",
        type=int,
        default=None,
        help="Override the maximum number of cases analyzed per owner per round.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run one check and exit instead of polling forever.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Persist dry_run=true in the shared settings: the server posts nothing (no auto-posted first response, no approval made on the server). A reviewer's PC has its own dry run (My settings).",
    )
    parser.add_argument(
        "--auto-post-first-response",
        choices=("on", "off"),
        help="Persist the option: a case's first reply asking the customer for missing items posts without review.",
    )
    return parser


def _initialize_services() -> None:
    """Initialize the non-Flask services required by HandsfreeRunner."""
    from configs.set_up_app import set_up

    # set_up() initializes paths, credentials, DriverManager, LLM helpers,
    # Wi-Fi/BT agents and skills. Passing None avoids creating a web server;
    # Handsfree analysis itself does not need Socket.IO.
    set_up(None)


def _initialize_sso_only() -> None:
    # Not set_up(): its background prewarm would start its own SSO on the same profile.
    from configs.global_configs import app_config
    from services.driver_manage_service import DriverManager
    from utils import helpers

    avatarfiles_dir, _driver_dir, _prompt_dir = helpers.init_download_dir()
    app_config.set_avatarfiles_dir(avatarfiles_dir)
    if app_config.driver_manager is None:
        app_config.set_driver_manager(DriverManager(avatarfiles_dir))


def _sso_login() -> int:
    from services.case_info_service import CaseService

    _initialize_sso_only()
    print("[handsfree-cli] a Chrome window will open: sign in with your Intel account "
          "(choose 'Stay signed in' if asked). Waiting up to 10 minutes.")
    try:
        CaseService.interactive_sso_login()
    except Exception as e:
        print(f"[handsfree-cli] sign-in failed: {e}", file=sys.stderr)
        return 1
    print("[handsfree-cli] sign-in saved and verified in the background; profile: "
          f"{CaseService._sso_profile_dir()}")
    return 0


def _schedule_check() -> int:
    """Does the Beacon page schedule the rounds on this machine right now?
    Reads the shared config and nothing else — no services, no Chrome — so a
    scheduled task can ask BEFORE its sign-in check opens the SSO Chrome
    profile that the in-app scheduler is using."""
    from .queue import HandsfreeShareUnavailable
    from .scheduler import auto_scan_refusal, scheduled_in_app_here
    try:
        cfg = _store().load_config()
    except HandsfreeShareUnavailable as e:
        print(f"[handsfree-cli] {e}", file=sys.stderr)
        return 1
    refusal = auto_scan_refusal(cfg)
    if refusal:
        print(f"[handsfree-cli] round skipped: {refusal}", file=sys.stderr)
        return EXIT_NOT_THE_SERVER
    reason = scheduled_in_app_here(cfg)
    if reason:
        print(f"[handsfree-cli] round skipped: {reason}", file=sys.stderr)
        return EXIT_SCHEDULED_IN_APP
    print("[handsfree-cli] the Beacon page does not schedule the rounds on this machine")
    return 0


def _status() -> int:
    """--status: one verdict line and the facts behind it (server_health).
    Reads the shared folder only - no services, no Chrome - so it answers in
    a second on any PC, not only on the server."""
    from . import server_health
    from .queue import HandsfreeShareUnavailable
    try:
        rep = server_health.report(_store())
    except (HandsfreeShareUnavailable, OSError) as e:
        print(f"[handsfree-cli] server status unknown: {e}", file=sys.stderr)
        return 1
    mark = {"ok": "OK", "warn": "CHECK", "down": "DOWN"}.get(rep["level"], "CHECK")
    print(f"[{mark}] {rep['label']}")
    for line in rep["lines"]:
        print(f"    {line}")
    return 0 if rep["level"] == "ok" else 1


def _round_not_started(store, reason: str) -> bool:
    """Record a CLI round that could not start as the server's last round
    ("failed: <reason>"). The caller has checked that the rounds here are this
    CLI's. No activity is touched: the round never ran. True when the record
    holds it."""
    from . import server_health
    result = "failed: " + " ".join(str(reason or "the round did not start").split())[:300]
    try:
        server_health.round_finished(store, "cli", result, runner="cli")
        return server_health.read(store).get("round_result") == result
    except Exception as e:
        print(f"[handsfree-cli] failed round not recorded: {type(e).__name__}: {e}", file=sys.stderr)
        return False


def _report_failure(reason: str) -> int:
    """--report-failure: a scheduled round that failed before it started (the
    wrapper's sign-in check, an owners file that is gone) is recorded as the
    server's last round. Without it only the server's own last_status.txt
    knows, and every other PC keeps reading the last round that worked as
    "Server OK" - for up to a day, while no round can run.

    Reads and writes the share only. Nothing is written for a round that
    stepped aside on purpose: on a machine that is not the registered server
    (exit 5), or while the Beacon page schedules the rounds here (exit 3)."""
    import socket
    from .queue import HandsfreeShareUnavailable
    from .scheduler import auto_scan_refusal, pinned_server, scheduled_in_app_here
    try:
        store = _store()
        cfg = store.load_config()
    except (HandsfreeShareUnavailable, OSError) as e:
        print(f"[handsfree-cli] failed round not recorded: {e}", file=sys.stderr)
        return 1
    refusal = auto_scan_refusal(cfg)
    if not refusal and pinned_server(cfg) != socket.gethostname().casefold():
        refusal = "this machine is not the registered Beacon server"
    if refusal:
        print(f"[handsfree-cli] failed round not recorded: {refusal}", file=sys.stderr)
        return EXIT_NOT_THE_SERVER
    in_app = scheduled_in_app_here(cfg)
    if in_app:
        print(f"[handsfree-cli] failed round not recorded: {in_app}", file=sys.stderr)
        return EXIT_SCHEDULED_IN_APP
    if not _round_not_started(store, reason):
        return 1
    print("[handsfree-cli] recorded in the server's status for every PC: the round did not start "
          f"({' '.join(str(reason).split())[:300]})")
    return 0


def _claim_server() -> int:
    """--claim-server: this machine becomes the one Beacon server. Reads and
    writes the shared config only - no services, no Chrome."""
    import socket
    from .queue import HandsfreeShareUnavailable
    from .scheduler import claim_server, pinned_server
    try:
        store = _store()
        before = pinned_server(store.load_config())
        holder = claim_server(store, take_over=True)
    except (HandsfreeShareUnavailable, OSError, ValueError) as e:
        print(f"[handsfree-cli] server role not claimed: {e}", file=sys.stderr)
        return 1
    here = socket.gethostname()
    if holder.casefold() != here.casefold():
        print(f"[handsfree-cli] server role not claimed: the shared config names {holder}",
              file=sys.stderr)
        return 1
    if before == here.casefold():
        print(f"[handsfree-cli] {here} already is the Beacon server; nothing changed")
    elif before:
        print(f"[handsfree-cli] {here} is now the Beacon server (was {before}). An in-app "
              f"schedule that was ON on {before} is switched off: press Start on this machine. "
              f"Beacon on {before} runs as a client from its next request on.")
    else:
        print(f"[handsfree-cli] {here} is now the Beacon server (nobody was registered)")
    return 0


def _sso_check() -> int:
    from datetime import datetime
    from services.case_info_service import CaseService

    _initialize_sso_only()
    try:
        CaseService.verify_saved_sign_in()
    except Exception as e:
        print(f"[handsfree-cli] {datetime.now():%Y-%m-%d %H:%M} SSO check FAILED: {e}")
        return 1
    print(f"[handsfree-cli] {datetime.now():%Y-%m-%d %H:%M} SSO check OK "
          "(Salesforce + esft signed in unattended)")
    return 0


def _sso_refresh() -> int:
    from datetime import datetime
    from services.case_info_service import CaseService

    _initialize_sso_only()
    if not os.path.isdir(CaseService._sso_profile_dir()):
        print("[handsfree-cli] no saved sign-in profile here: this machine signs in with "
              "its Windows account, so check that account (or run --sso-login)")
        return 1
    try:
        CaseService.interactive_sso_login(wait_s=_SSO_REFRESH_WAIT_S)
    except Exception as e:
        print(f"[handsfree-cli] {datetime.now():%Y-%m-%d %H:%M} SSO refresh FAILED "
              f"(a person must run --sso-login on this machine): {e}")
        return 1
    print(f"[handsfree-cli] {datetime.now():%Y-%m-%d %H:%M} SSO refresh OK "
          "(saved sign-in renewed without a password)")
    return 0


def _store():
    from .queue import open_store

    return open_store()


def _wait_for_run() -> dict:
    from . import orchestrator

    while True:
        state = orchestrator.get_run_state()
        if state.get("status") != "running":
            return state
        time.sleep(1)


def _refresh_latest_driver_if_due(store=None) -> bool:
    """Keep the latest released driver current from a CLI run. In the app
    the Beacon server's scheduler does this once a day; a server that runs
    only this CLI (Task Scheduler, --interval) has no such thread, so on a
    fresh share the drafts' driver check stayed "skipped" and a stored value
    went stale. Called before every scan: reads the shared settings, and
    only when a refresh is due (never fetched, a day old, a failed fetch two
    hours ago, or "Refresh now" pressed on a page) opens the dashboard.
    Returns True when a fetch was attempted; never fails the round."""
    try:
        from configs.global_configs import app_config
        from .driver_release import is_refresh_due, refresh_latest_driver
        if getattr(app_config, "driver_manager", None) is None:
            return False                      # no Chrome in this process
        store = store or _store()
        if not is_refresh_due(store.load_config()):
            return False
        print("[handsfree-cli] latest driver: reading the PAE Wi-Fi Dashboard (a refresh is due)")
        res = refresh_latest_driver(store)    # never raises; keeps the old value on failure
        if not res.get("ok"):
            print(f"[handsfree-cli] latest driver not refreshed: {res.get('error')} "
                  "(the stored value is kept; retried later)")
        return True
    except Exception as e:
        print(f"[handsfree-cli] latest driver refresh skipped: {type(e).__name__}: {e}")
        return False


def _run_once(owner: str = "", list_views: Optional[list[str]] = None) -> int:
    from . import orchestrator

    store = _store()
    _refresh_latest_driver_if_due(store)
    max_cases = int(store.load_config().get("max_cases_per_run") or 3)
    summary = orchestrator.run_auto_scan(store, owner, max_cases, trigger="cli",
                                         list_views=list_views)
    if not summary.get("ok"):
        print(f"[handsfree-cli] scan failed: {summary.get('error')}")
        return 1
    errors = [c["case_nbr"] for c in summary["cases"] if c.get("mode") == "error"]
    print(f"[handsfree-cli] scan finished: {len(summary['cases'])} case(s) run"
          + (f", failed: {', '.join(errors)}" if errors else ""))
    return 1 if errors else 0


def _cleanup() -> None:
    """Retention housekeeping after an owner round; never fails the run."""
    from . import orchestrator

    try:
        res = orchestrator.cleanup_queue(_store())
        print(f"[handsfree-cli] cleanup: {res['drafts_removed']} draft(s), "
              f"{res['log_folders_removed']} log folder(s) removed "
              f"(retention {res['retention_days']} days; "
              f"{len(res['closed_cases'])} closed case(s))")
    except Exception as e:
        print(f"[handsfree-cli] cleanup skipped: {type(e).__name__}: {e}")


def _run_case_once(case_nbr: str) -> int:
    from . import orchestrator

    _refresh_latest_driver_if_due()
    result = orchestrator.start_case_run(case_nbr)
    if not result.get("ok"):
        print(f"[handsfree-cli] case run could not start: {result.get('error')}")
        return 1
    state = _wait_for_run()
    status = state.get("status")
    print(f"[handsfree-cli] case {result['case_nbr']} finished with status={status}")
    if state.get("error"):
        print(f"[handsfree-cli] error: {state['error']}")
    return 0 if status == "done" else 1


def _load_owners(args) -> list[str]:
    if args.owner is not None:
        owners = [args.owner.strip()]
    else:
        # One reader for the file, shared with the Beacon page's "owners
        # file" source (scheduler.read_owners_file).
        from .scheduler import read_owners_file
        owners = read_owners_file(args.owners_file)

    unique = []
    seen = set()
    for owner in owners:
        key = owner.casefold()
        if owner and key not in seen:
            unique.append(owner)
            seen.add(key)
    if not unique:
        raise ValueError("owner list is empty")
    return unique


def _load_list_views(args) -> list[str]:
    from .scheduler import MAX_LIST_VIEWS

    views = []
    for name in args.list_view:
        name = name.strip()
        if name and name not in views:
            views.append(name)
    if not views:
        raise ValueError("--list-view is empty")
    if len(views) > MAX_LIST_VIEWS:
        raise ValueError(f"at most {MAX_LIST_VIEWS} --list-view values")
    return views


@contextmanager
def _round_record():
    """Report this CLI round in the server's status record on the share
    (server_health), so every PC sees when the server last ran one."""
    from . import server_health
    try:
        store = _store()
    except Exception:
        yield {}
        return
    with server_health.round_run(store, "cli", runner="cli") as outcome:
        yield outcome


def _run_owners(owners: list[str]) -> int:
    failures = []
    with _round_record() as outcome:
        for owner in owners:
            print(f"[handsfree-cli] checking owner {owner!r}")
            if _run_once(owner) != 0:
                failures.append(owner)
        outcome["result"] = (f"failed: owner check(s) of {', '.join(failures)}" if failures
                             else f"{len(owners)} owner(s) checked")
        _cleanup()
    if failures:
        print("[handsfree-cli] failed owner check(s): " + ", ".join(failures))
        return 1
    return 0


def _run_list_views(views: list[str]) -> int:
    print("[handsfree-cli] checking list view(s) " + ", ".join(repr(v) for v in views))
    with _round_record() as outcome:
        rc = _run_once(list_views=views)
        outcome["result"] = ("failed: list view scan" if rc else
                             f"{len(views)} list view(s) checked")
        _cleanup()
    return rc


def main(argv: Optional[list[str]] = None) -> int:
    _configure_output()
    args = _build_parser().parse_args(argv)
    if args.sso_login:
        return _sso_login()
    if args.sso_check:
        return _sso_check()
    if args.sso_refresh:
        return _sso_refresh()
    if args.schedule_check:
        return _schedule_check()
    if args.claim_server:
        return _claim_server()
    if args.status:
        return _status()
    if args.report_failure is not None:
        return _report_failure(args.report_failure)
    if args.interval <= 0:
        print("[handsfree-cli] --interval must be greater than zero", file=sys.stderr)
        return 2
    if args.max_cases is not None and not 1 <= args.max_cases <= 15:
        print("[handsfree-cli] --max-cases must be between 1 and 15", file=sys.stderr)
        return 2
    if args.case_number is not None and not args.once:
        print("[handsfree-cli] --case-number requires --once", file=sys.stderr)
        return 2
    if args.case_number is not None:
        # The repository's one definition of a typed IPS case number
        # (utils/check_ips_utils): 6-8 digits, zero-padded to eight, leading 0.
        from utils.check_ips_utils import normalise_ips
        case_number = normalise_ips(args.case_number)
        if not case_number:
            print(f"[handsfree-cli] --case-number {args.case_number!r} is not an IPS "
                  "case number (six to eight digits, e.g. 01009610)", file=sys.stderr)
            return 2
        args.case_number = case_number
    try:
        views = _load_list_views(args) if args.list_view is not None else []
        owners = ([] if args.case_number is not None or views
                  else _load_owners(args))
    except ValueError as e:
        print(f"[handsfree-cli] {e}", file=sys.stderr)
        if args.owners_file is not None:
            # An owners file that is gone or empty: the scheduled round did
            # not start, and the other PCs should not read the last one as OK.
            _report_failure(str(e))
        return 2

    # The shared folder first (only the config is read here): a round that
    # must step aside does so before the two-minute service boot.
    from .queue import HandsfreeShareUnavailable
    try:
        store = _store()
    except HandsfreeShareUnavailable as e:
        print(f"[handsfree-cli] {e}", file=sys.stderr)
        return 1
    if args.case_number is None:
        # One scheduler per server: an owner / list-view round steps aside
        # while the Beacon page (app.py --handsfree-role server) schedules the
        # rounds on this machine. A single explicit --case-number run is manual
        # and always allowed.
        from .scheduler import auto_scan_refusal, claim_server, scheduled_in_app_here
        # A round is server work: with nobody registered, the machine that
        # runs it registers (a server that only runs the scheduled task never
        # starts the app). A registered server keeps the role.
        claim_server(store)
        cfg = store.load_config()
        refusal = auto_scan_refusal(cfg)
        if refusal:
            print(f"[handsfree-cli] round refused: {refusal}", file=sys.stderr)
            return 1
        reason = scheduled_in_app_here(cfg)
        if reason:
            print(f"[handsfree-cli] round skipped: {reason}", file=sys.stderr)
            return EXIT_SCHEDULED_IN_APP

    print("[handsfree-cli] initializing analysis services (no web UI)")
    try:
        _initialize_services()
    except Exception as e:
        if args.case_number is None:      # (the role and the schedule were checked above)
            _round_not_started(store, f"analysis services did not start: {type(e).__name__}: {e}")
        raise
    updates = {}
    if args.owner is not None:
        updates["owner_name"] = owners[0]
    if args.max_cases is not None:
        updates["max_cases_per_run"] = args.max_cases
    if args.dry_run:
        updates["dry_run"] = True
    if args.auto_post_first_response is not None:
        updates["auto_post_first_response"] = args.auto_post_first_response == "on"
    cfg = store.save_config(updates)
    posting = (f"dry_run={cfg['dry_run']}, "
               f"auto_post_first_response={cfg.get('auto_post_first_response', False)}")
    print(
        (f"[handsfree-cli] case_number={args.case_number!r}, "
         f"max_cases={cfg['max_cases_per_run']}, {posting}"
         if args.case_number is not None else
         f"[handsfree-cli] list_views={views}, "
         f"max_cases={cfg['max_cases_per_run']}, {posting}"
         if views else
         f"[handsfree-cli] owners={len(owners)}, "
         f"max_cases={cfg['max_cases_per_run']}, {posting}")
    )

    if args.case_number is not None:
        return _run_case_once(args.case_number)

    run_round = ((lambda: _run_list_views(views)) if views
                 else (lambda: _run_owners(owners)))
    if args.once:
        return run_round()

    print(f"[handsfree-cli] polling "
          + (f"{len(views)} list view(s)" if views else f"{len(owners)} owner(s)")
          + f" for new cases and customer updates every {args.interval:g}s; "
          "press Ctrl+C to stop")
    try:
        _poll(run_round, store, args.interval)
    except KeyboardInterrupt:
        print("\n[handsfree-cli] stopped")
    return 0


def _poll(run_round, store, interval: float, *, rounds=None, sleep=time.sleep) -> int:
    """The --interval loop; returns the number of rounds that ran.

    One scheduler per server holds for a long-lived CLI too: the startup
    check in main() only covers the moment the process started, so the
    shared config is read again before EVERY round. While the Beacon page
    schedules the rounds on this machine the round is skipped; the loop keeps
    polling and resumes by itself once that schedule is switched off.
    `rounds` / `sleep` exist for the smoke test."""
    from .scheduler import auto_scan_refusal, scheduled_in_app_here
    ran = turn = 0
    while rounds is None or turn < rounds:
        turn += 1
        try:
            cfg = store.load_config()
            reason = auto_scan_refusal(cfg) or scheduled_in_app_here(cfg)
            if reason:
                print(f"[handsfree-cli] {datetime.now():%Y-%m-%d %H:%M} round skipped: {reason}")
            else:
                run_round()
                ran += 1
        except Exception as e:
            # One bad round (share or IPS briefly unreachable) must not end the loop.
            print(f"[handsfree-cli] {datetime.now():%Y-%m-%d %H:%M} round FAILED: "
                  f"{type(e).__name__}: {e}")
        next_at = datetime.now() + timedelta(seconds=interval)
        print(f"[handsfree-cli] next round at {next_at:%Y-%m-%d %H:%M}")
        sleep(interval)
    return ran


if __name__ == "__main__":
    raise SystemExit(main())
