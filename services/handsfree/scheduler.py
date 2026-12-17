"""
Automatic analysis scheduler: runs orchestrator.run_auto_scan on a cadence.

Config (HandsfreeStore config.json):
    auto_check_enabled   bool
    auto_check_mode      "4h" | "8h" | "nightly"   (nightly = every day 23:00 local)
    auto_check_host      str                        machine that pressed Start: the
                                                    config is shared, only that
                                                    machine runs the rounds
    server_host          str                        the one machine allowed to run
                                                    automatic scans and serve case
                                                    requests; empty = any server role
    auto_check_max_cases int                        cases per round (newest first)
    auto_source          "owner" | "list_view" | "owners_file"
                                                    what a round scans (default owner)
    auto_owners          [str]                      up to MAX_OWNERS IPS Owner.Name
                                                    for the owner source; empty =
                                                    the Settings owner_name
    auto_owners_file     str                        owners_file source: path (on the
                                                    machine that runs the round) of
                                                    the CLI's --owners-file text file,
                                                    one Owner.Name per line
    auto_list_views      [str]                      up to MAX_LIST_VIEWS IPS list view
                                                    developer names; a round runs the
                                                    union of their cases (closed cases
                                                    only in trial mode)
    auto_list_view       str                        legacy single name (first of the list)
    auto_next_run_at     ISO local                  persisted so a restart resumes
    auto_last_scan_at    ISO UTC                    written by run_auto_scan
    auto_last_result     str                        "<n> case(s) run" / "failed: …"
    email_watch_enabled  bool                       also scan an Outlook folder each round
    email_folder         str                        "Inbox" or "Inbox/<subfolder>"
    email_lookback_days  int                        how far back a round looks
    email_max_per_round  int                        cases per round from mail
    email_reply_all      bool                       Reply all (default) or Reply
    email_last_scan_at / email_last_result          written by run_email_scan
    latest_driver / latest_driver_manual / latest_driver_checked_at /
    latest_driver_last_attempt_at / latest_driver_error / latest_driver_rows_count /
    latest_driver_refresh_requested_at              the latest released Wi-Fi driver
                                                    (driver_release.py): the server
                                                    re-reads the PAE Wi-Fi Dashboard
                                                    once a day, or when a page pressed
                                                    "Refresh now"; the Settings override
                                                    (latest_driver_manual) wins when set

One daemon thread per SERVER process (role() == "server": app.py
--handsfree-role server / INTELAVATAR_HANDSFREE_ROLE), started by the
blueprint when it registers and by configure(enabled=True); it re-reads the
config every tick so Start/Stop/mode changes from the UI need no restart. A
client (a reviewer's PC, the default role) never starts it: it sees the
schedule read-only and keeps "Run now". Drafts land in the review queue —
nothing is ever posted here.
"""

from __future__ import annotations

import os
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta
from typing import Optional

from .driver_release import effective_latest_driver, is_refresh_due, refresh_latest_driver

MODES = {"4h": "every 4 hours", "8h": "every 8 hours",
         "nightly": "once overnight (23:00)"}
_TICK_S = 30
_NIGHTLY_HOUR = 23

_thread: Optional[threading.Thread] = None
_thread_lock = threading.Lock()
_running = threading.Event()


def next_run_after(mode: str, now: datetime, first: bool = False) -> datetime:
    """When the next round is due, given the mode and the time the previous
    one started (or, with first=True, the moment Start was pressed: interval
    modes run right away, nightly waits for the next 23:00). Pure."""
    if mode == "nightly":
        due = now.replace(hour=_NIGHTLY_HOUR, minute=0, second=0, microsecond=0)
        return due if due > now else due + timedelta(days=1)
    hours = {"4h": 4, "8h": 8}.get(mode, 4)
    return now if first else now + timedelta(hours=hours)


def _store():
    from .orchestrator import _store as orchestrator_store
    return orchestrator_store()


ROLES = ("client", "server")


def role() -> str:
    """This machine's Handsfree role: app_config.handsfree_role (set by app.py
    from --handsfree-role), else the INTELAVATAR_HANDSFREE_ROLE environment
    variable, else "client". Anything unknown is a client."""
    import os
    try:
        from configs.global_configs import app_config
        value = getattr(app_config, "handsfree_role", "") or ""
    except Exception:
        value = ""
    value = (str(value) or os.environ.get("INTELAVATAR_HANDSFREE_ROLE", "")).strip().lower()
    return value if value in ROLES else "client"


BUNDLED_ROLE_FILE = "handsfree_role.txt"


def bundled_role(base: Optional[str] = None) -> str:
    """The role baked into a packaged build: the first line of
    handsfree_role.txt next to the bundled files (PyInstaller's _MEIPASS,
    i.e. the _internal folder of the Client / Server package). "" when
    there is no such file or it names no known role — a source checkout has
    none, so the flag, the environment or 'client' decide there."""
    base = base or getattr(sys, "_MEIPASS", "")
    if not base:
        return ""
    try:
        with open(os.path.join(base, BUNDLED_ROLE_FILE), encoding="utf-8") as fh:
            value = fh.readline().strip().lower()
    except OSError:
        return ""
    return value if value in ROLES else ""


def started_as() -> str:
    """The role this process was STARTED with. It differs from role() only
    for a server start on a machine that is not the registered server
    (settle_server_role): that process runs as a client."""
    try:
        from configs.global_configs import app_config
        value = str(getattr(app_config, "handsfree_started_as", "") or "").strip().lower()
    except Exception:
        value = ""
    return value if value in ROLES else role()


def running_info(instance_url: str, timeout: float = 5.0) -> dict:
    """What the Avatar already running at instance_url says about itself over
    its own /handsfree/auto: {"role", "started_as", "server_host"}, each ""
    when it cannot be asked (an older build, or still starting)."""
    import json
    from urllib.request import ProxyHandler, Request, build_opener
    info = {"role": "", "started_as": "", "server_host": ""}
    try:
        req = Request(str(instance_url).rstrip("/") + "/handsfree/auto")
        with build_opener(ProxyHandler({})).open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:
        return info
    for key in ("role", "started_as"):
        value = str(data.get(key) or "").strip().lower()
        info[key] = value if value in ROLES else ""
    info["server_host"] = str(data.get("server_host") or "").strip()
    return info


def running_role(instance_url: str, timeout: float = 5.0) -> str:
    """The Beacon role of the Avatar already running at instance_url:
    "server", "client", or "" when it cannot be asked (running_info)."""
    return running_info(instance_url, timeout)["role"]


def role_mismatch(wanted: str, running: str, instance_url: str = "",
                  running_started_as: str = "", registered_server: str = "") -> str:
    """Why the Avatar that is already running cannot stand in for the one
    being started, or "" when it can. The role is fixed per process, and
    only a SERVER serves the clients' case requests and runs the scheduled
    rounds — so starting the Beacon Server while a client (or an older
    build) is running must not just open that instance's page and exit:
    nothing would be served. A client start is content with any instance.
    So is a server start when the running instance was itself started as the
    server and stepped down (running_started_as == "server") AND another
    machine still is the registered server (registered_server, as that
    instance reads it from the shared config): starting it again changes
    nothing. Once this PC is the registered server (--claim-server), or when
    the registration cannot be told, the instance that stepped down is a
    client like any other: it must be stopped, or nothing would be served."""
    if str(wanted or "").lower() != "server" or str(running or "").lower() == "server":
        return ""
    where = f" at {instance_url}" if instance_url else ""
    if str(running_started_as or "").lower() == "server":
        holder = str(registered_server or "").strip()
        if holder and holder.casefold() != _this_host():
            return ""
        why = ("this PC is the registered Beacon server now" if holder else
               "which machine is the registered Beacon server could not be read")
        return (f"Avatar is already running{where}. It was started as the Beacon server and "
                f"stepped down to a client, and {why} - but the role is fixed per process, so "
                "it still serves no case requests and runs no rounds. The Beacon SERVER was "
                "not started: stop that Avatar first (its tray icon > Exit, or close its "
                "console window), then start the Beacon Server again.")
    what = (f"as the Beacon {str(running).upper()}" if running
            else "without the Beacon server role (an older build, or still starting)")
    return (f"Avatar is already running{where} {what}, so the Beacon SERVER was not started: "
            "case requests and scheduled rounds would stay unserved. The role is fixed per "
            "process - stop that Avatar first (its tray icon > Exit, or close its console "
            "window), then start the Beacon Server again.")


def _shared_config(cfg: Optional[dict] = None) -> dict:
    """The shared config: the one handed in, or read now. One that could not
    be read carries queue.CONFIG_UNREADABLE (the reason) next to the defaults."""
    if cfg is not None:
        return cfg
    from .queue import CONFIG_UNREADABLE
    try:
        return _store().load_config()
    except Exception as e:
        return {CONFIG_UNREADABLE: f"{type(e).__name__}: {e}"}


def registration_unverified(cfg: Optional[dict] = None) -> str:
    """Why nobody can tell right now which machine is the Beacon server, or
    "" when the shared config was read. The defaults that stand in for a
    config that could not be read name no server, and that is not "no server
    is registered": a server whose role was taken over would take it for
    leave to go on. Every tick and every request reads the config again."""
    from .queue import CONFIG_UNREADABLE
    why = str(_shared_config(cfg).get(CONFIG_UNREADABLE) or "")
    if not why:
        return ""
    return (f"the shared Beacon settings cannot be read right now ({why}), so which machine "
            "is the Beacon server cannot be confirmed. Nothing that only the server does "
            "runs on this PC until they can be read again.")


def pinned_server(cfg: Optional[dict] = None) -> str:
    """The shared config's server_host (casefolded), "" when unset - and ""
    for a config that could not be read: registration_unverified() tells the
    two apart."""
    return str(_shared_config(cfg).get("server_host") or "").strip().casefold()


def auto_scan_refusal(cfg: Optional[dict] = None) -> str:
    """Why this machine may not run an automatic scan (Start/Stop, Run now,
    round settings, a CLI round), or "" when it may. A registration that
    cannot be read is a refusal, not a leave."""
    cfg = _shared_config(cfg)
    unverified = registration_unverified(cfg)
    if unverified:
        return unverified
    pinned = pinned_server(cfg)
    if not pinned or pinned == _this_host():
        return ""
    return (f"automatic scans run only on the Beacon server ({pinned}). On this PC use "
            "'Analyze this case': the server analyzes the case and the draft shows in the queue.")


def can_schedule_here(cfg: Optional[dict] = None) -> bool:
    """Only the server role may start the schedule, run its rounds and serve
    the case requests - and only on server_host when one is set."""
    return role() == "server" and not auto_scan_refusal(cfg)


def server_only_refusal(cfg: Optional[dict] = None) -> str:
    """Why this PC may not do what only the Beacon server does (run a scan,
    change the shared settings), or "" when it is the server. Covers a
    client, a server start that stepped down, and a server whose role was
    taken over while it runs - and a server that cannot read who the server
    is right now."""
    cfg = _shared_config(cfg)
    if can_schedule_here(cfg):
        return ""
    if role() == "server" and registration_unverified(cfg):
        return registration_unverified(cfg)
    return (f"only the Beacon server{_other_server(cfg)} does this. On this PC use "
            "'Analyze this case': the server analyzes the case and the draft shows in the "
            "review queue.")


def server_setting_refusal(cfg: Optional[dict] = None) -> str:
    """Why this PC may not save a setting that belongs to the Beacon server,
    or "" when it is the server. The caller names the settings in front."""
    cfg = _shared_config(cfg)
    if can_schedule_here(cfg):
        return ""
    if role() == "server" and registration_unverified(cfg):
        return "not saved: " + registration_unverified(cfg)
    return (f"set on the Beacon server{_other_server(cfg)}, not on this PC. Here you can "
            "change dry run and Post backend.")


def _other_server(cfg: Optional[dict] = None) -> str:
    """' (host)' when another machine is the registered server, else ''."""
    pinned = pinned_server(cfg)
    return f" ({pinned})" if pinned and pinned != _this_host() else ""


def claim_server(store=None, take_over: bool = False) -> str:
    """Register this machine as the Beacon server in the shared config when
    nobody is (HandsfreeStore.claim_server_host); returns the machine that
    holds the role afterwards, as registered."""
    import socket
    store = store if store is not None else _store()
    return store.claim_server_host(socket.gethostname(), take_over=take_over)


def stepped_down_message(holder: str) -> str:
    return (f"The Beacon server is {holder}. This PC was started with the server role but "
            "is not that machine, so it runs as a Beacon client: it reviews drafts and sends "
            "'Analyze this case' requests to the server, and runs no scans of its own. "
            f"To move the server role to this PC, stop Beacon on {holder} and run "
            "'python -m services.handsfree.cli --claim-server' here.")


def settle_server_role(store=None) -> str:
    """For a process started with the server role, before the app is built:
    claim the role, and step down to a client when another machine holds it.
    Returns "" when this machine is the server, else the notice to show.
    Raises what the store raises when the share cannot be read or written -
    the caller retries: a server never continues unregistered."""
    from configs.global_configs import app_config
    app_config.handsfree_started_as = "server"
    holder = claim_server(store)
    if holder.casefold() == _this_host():
        return ""
    app_config.handsfree_role = "client"
    return stepped_down_message(holder)


def settle_server_role_when_reachable(settle=settle_server_role, sleep=time.sleep,
                                      interval_s: float = 30) -> str:
    """settle_server_role(), retried until the shared config answers: the
    share can drop between the boot check and the claim, and a server that
    went on without registering could become a second one."""
    attempt = 0
    while True:
        attempt += 1
        try:
            return settle()
        except Exception as e:
            print(f"[handsfree.server] server role not settled yet (try {attempt}): "
                  f"{type(e).__name__}: {e} - next try in {interval_s:g}s")
            sleep(interval_s)


_BOOT_RETRY_S = 30


def server_boot_problems() -> list[str]:
    """What a Beacon server cannot work without yet: the keys share (read once
    at boot for Snowflake and the LLM), the Handsfree shared folder and a
    network route to Snowflake. [] when all of them answer."""
    from configs.path_configs import KEY_PATH_bkup, KEY_PATH_prim, KEY_SHARE_TIMEOUT_SEC
    from services.snowflake_service import route_problem
    from utils.helpers import get_load_path
    from .queue import HandsfreeShareUnavailable, handsfree_root
    problems = []
    if not get_load_path(KEY_PATH_prim, KEY_PATH_bkup, timeout_sec=KEY_SHARE_TIMEOUT_SEC, label="key"):
        problems.append("keys share unreachable")
    try:
        handsfree_root()
    except HandsfreeShareUnavailable as e:
        problems.append(str(e))
    route = route_problem()
    if route:
        problems.append(route)
    return problems


def wait_until_server_can_boot(check=server_boot_problems, sleep=time.sleep,
                               interval_s: float = _BOOT_RETRY_S) -> int:
    """Block until check() reports nothing missing; returns the checks made.
    No time limit: a server started at boot before Wi-Fi/VPN is up starts
    the moment the network is, instead of booting without its keys."""
    attempt = 0
    while True:
        attempt += 1
        problems = check()
        if not problems:
            print(f"[handsfree.server] shares and network ready (check {attempt})")
            return attempt
        print(f"[handsfree.server] not starting yet (check {attempt}): " + "; ".join(problems)
              + f" - next check in {interval_s:g}s")
        sleep(interval_s)


def _this_host() -> str:
    import socket
    return socket.gethostname().casefold()


def _runs_here(cfg: dict) -> bool:
    """The schedule is pinned to the machine that pressed Start (the config
    is shared by every PC); a second server would otherwise run every round
    twice."""
    return str(cfg.get("auto_check_host") or "").casefold() == _this_host()


MAX_LIST_VIEWS = 3
MAX_OWNERS = 10


SOURCES = ("owner", "list_view", "owners_file")


def _source(cfg: dict) -> str:
    value = str(cfg.get("auto_source") or "")
    return value if value in SOURCES else "owner"


def read_owners_file(path) -> list[str]:
    """The owners in a CLI owners file: UTF-8 (BOM allowed), one Owner.Name
    per line, blank lines and # comments ignored, deduped case-insensitively
    in file order. Raises ValueError when the file cannot be read."""
    from pathlib import Path
    p = Path(str(path).strip())
    if not p.is_file():
        raise ValueError(f"owners file not found: {p}")
    try:
        lines = p.read_text(encoding="utf-8-sig").splitlines()
    except OSError as e:
        raise ValueError(f"cannot read owners file {p}: {e}") from e
    out: list[str] = []
    seen: set = set()
    for line in lines:
        name = line.strip()
        if not name or name.startswith("#") or name.casefold() in seen:
            continue
        out.append(name)
        seen.add(name.casefold())
    return out


def _owners_file_info(cfg: dict) -> tuple[list[str], str]:
    """(owners, error) of the configured owners file."""
    path = str(cfg.get("auto_owners_file") or "").strip()
    if not path:
        return [], "no owners file configured"
    try:
        owners = read_owners_file(path)
    except ValueError as e:
        return [], str(e)
    return owners, ("" if owners else f"owners file is empty: {path}")


def _clean_views(values) -> list[str]:
    """Strip / drop empties / dedupe (order kept) / cap at MAX_LIST_VIEWS."""
    if isinstance(values, str):
        values = [values]
    out: list[str] = []
    for v in values or []:
        name = str(v or "").strip()
        if name and name not in out:
            out.append(name)
    return out[:MAX_LIST_VIEWS]


def _list_views(cfg: dict) -> list[str]:
    # auto_list_view / trial_list_view: where the single name lived before
    # several views could be chosen (2026-10-15 / 2026-10-14).
    views = _clean_views(cfg.get("auto_list_views"))
    if not views:
        views = _clean_views(cfg.get("auto_list_view") or cfg.get("trial_list_view") or "")
    return views


def _list_view(cfg: dict) -> str:
    views = _list_views(cfg)
    return views[0] if views else ""


def _clean_owners(values) -> list[str]:
    """Strip / drop empties / dedupe case-insensitively (order kept) / cap."""
    if isinstance(values, str):
        values = [values]
    out: list[str] = []
    seen: set = set()
    for v in values or []:
        name = str(v or "").strip()
        if name and name.casefold() not in seen:
            out.append(name)
            seen.add(name.casefold())
    return out[:MAX_OWNERS]


def _owners(cfg: dict) -> list[str]:
    """The owners a round scans: auto_owners, else the Settings owner_name
    (how every config looked before several owners could be chosen)."""
    owners = _clean_owners(cfg.get("auto_owners"))
    if not owners:
        owners = _clean_owners(cfg.get("owner_name") or "")
    return owners


def scan_target(cfg: dict) -> dict:
    """What a round scans, from the config:
    {"owner": str (first owner), "owners": [str], "list_views": [str],
     "list_view": str (first), "error": str}
    — error set when the chosen source is not configured."""
    if _source(cfg) == "list_view":
        views = _list_views(cfg)
        return {"owner": "", "owners": [], "list_views": views,
                "list_view": views[0] if views else "",
                "error": "" if views else "no IPS list view configured"}
    if _source(cfg) == "owners_file":
        # The CLI's --owners-file, read on the machine that runs the round.
        owners, error = _owners_file_info(cfg)
        return {"owner": owners[0] if owners else "", "owners": owners, "list_views": [],
                "list_view": "", "error": error}
    owners = _owners(cfg)
    return {"owner": owners[0] if owners else "", "owners": owners, "list_views": [],
            "list_view": "", "error": "" if owners else "no owner name configured"}


EMAIL_DEFAULTS = {"email_watch_enabled": False, "email_folder": "Inbox",
                  "email_lookback_days": 7, "email_max_per_round": 3,
                  "email_reply_all": True}


def _int(value, default: int) -> int:
    """int(value); the default only for an absent/blank/non-numeric value
    (0 is a value, clamped by the caller)."""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def email_settings(cfg: dict) -> dict:
    """run_email_scan keyword arguments from the config."""
    return {"folder": str(cfg.get("email_folder") or "Inbox").strip() or "Inbox",
            "max_cases": max(1, min(20, int(cfg.get("email_max_per_round") or 3))),
            "lookback_days": max(1, min(60, int(cfg.get("email_lookback_days") or 7))),
            "reply_all": bool(cfg.get("email_reply_all", True))}


def status(cfg: Optional[dict] = None) -> dict:
    cfg = cfg if cfg is not None else _store().load_config()
    em = email_settings(cfg)
    _latest = effective_latest_driver(cfg)
    return {
        "email_watch_enabled": bool(cfg.get("email_watch_enabled")),
        "email_folder": em["folder"],
        "email_lookback_days": em["lookback_days"],
        "email_max": em["max_cases"],
        "email_reply_all": em["reply_all"],
        "email_last_scan_at": cfg.get("email_last_scan_at") or "",
        "email_last_result": cfg.get("email_last_result") or "",
        "enabled": bool(cfg.get("auto_check_enabled")),
        "mode": cfg.get("auto_check_mode") or "nightly",
        "mode_label": MODES.get(cfg.get("auto_check_mode") or "nightly", ""),
        "max_cases": int(cfg.get("auto_check_max_cases") or 10),
        "source": _source(cfg),
        "owners": _owners(cfg),
        "max_owners": MAX_OWNERS,
        "owners_file": str(cfg.get("auto_owners_file") or "").strip(),
        "owners_file_owners": _owners_file_info(cfg)[0],
        "owners_file_error": _owners_file_info(cfg)[1],
        "list_view": _list_view(cfg),
        "list_views": _list_views(cfg),
        "max_list_views": MAX_LIST_VIEWS,
        "next_run_at": cfg.get("auto_next_run_at") or "",
        "last_scan_at": cfg.get("auto_last_scan_at") or "",
        "last_result": cfg.get("auto_last_result") or "",
        "running": _running.is_set(),
        "thread_alive": bool(_thread and _thread.is_alive()),
        # Where the schedule runs: this machine's role, the machine that
        # pressed Start, and whether that is this one.
        "role": role(),
        # A server start that stepped down reports role "client" and
        # started_as "server"; server_host is the registered server.
        "started_as": started_as(),
        "server_host": str(cfg.get("server_host") or "").strip(),
        "can_schedule": can_schedule_here(cfg),
        # Why this PC may not scan at all (server_host names another machine),
        # "" when it may: the page hides the settings that only matter to a
        # PC that scans (Max cases per run).
        "scan_refusal": auto_scan_refusal(cfg),
        "host": cfg.get("auto_check_host") or "",
        "runs_here": _runs_here(cfg),
        "cli_last_run": cli_last_run(),
        # Latest released Wi-Fi driver: the effective value (Settings override
        # or the report), the report's own value and how the last fetch went.
        "latest_driver": _latest[0],
        "latest_driver_source": _latest[1],
        "latest_driver_auto": str(cfg.get("latest_driver") or ""),
        "latest_driver_checked_at": str(cfg.get("latest_driver_checked_at") or ""),
        "latest_driver_error": str(cfg.get("latest_driver_error") or ""),
        "latest_driver_rows_count": int(cfg.get("latest_driver_rows_count") or 0),
        "latest_driver_refresh_pending": _refresh_pending(cfg),
    }


def _refresh_pending(cfg: dict) -> bool:
    """A page pressed "Refresh now" and the server has not fetched since."""
    req = str(cfg.get("latest_driver_refresh_requested_at") or "")
    att = str(cfg.get("latest_driver_last_attempt_at") or "")
    return bool(req) and (not att or req > att)


_CLI_STATUS_MAX_AGE_S = 24 * 3600


def scheduled_in_app_here(cfg: dict) -> str:
    """Non-empty when the Beacon page schedules the rounds on THIS machine
    (the CLI round must then stay out of the way): the reason text."""
    if cfg.get("auto_check_enabled") and _runs_here(cfg) and cfg.get("auto_check_host"):
        return (f"the Beacon page schedules the rounds on this server (host "
                f"{cfg.get('auto_check_host')}, {MODES.get(cfg.get('auto_check_mode') or 'nightly', '')}): "
                "stop it there before running the CLI round, or disable this scheduled task "
                "— one scheduler per server")
    return ""


def cli_last_run() -> str:
    """The Task Scheduler CLI's last_status.txt first line (tools/
    handsfree_server_run.py) when it is younger than a day, else "". The
    server page shows it next to an enabled schedule: both running means
    duplicate rounds and a Chrome profile opened twice. Local file only."""
    try:
        from configs.global_configs import app_config
        base = getattr(app_config, "avatarfiles_dir", None)
        if not base:
            return ""
        from pathlib import Path
        p = Path(base) / "logs" / "handsfree_server" / "last_status.txt"
        if time.time() - p.stat().st_mtime > _CLI_STATUS_MAX_AGE_S:
            return ""
        return (p.read_text(encoding="utf-8", errors="replace").splitlines() or [""])[0].strip()
    except Exception:
        return ""


def _settings_updates(max_cases=None, source=None, list_view=None,
                      list_views=None, owners=None, owners_file=None,
                      email_watch=None, email_folder=None,
                      email_lookback_days=None, email_max=None,
                      email_reply_all=None) -> dict:
    updates: dict = {}
    if max_cases is not None:
        updates["auto_check_max_cases"] = max(1, min(50, int(max_cases)))
    if owners is not None:
        updates["auto_owners"] = _clean_owners(owners)
    if owners_file is not None:
        updates["auto_owners_file"] = str(owners_file or "").strip()
    if email_watch is not None:
        updates["email_watch_enabled"] = bool(email_watch)
    if email_folder is not None:
        updates["email_folder"] = str(email_folder).strip() or "Inbox"
    if email_lookback_days is not None:
        updates["email_lookback_days"] = max(1, min(60, _int(email_lookback_days, 7)))
    if email_max is not None:
        updates["email_max_per_round"] = max(1, min(20, _int(email_max, 3)))
    if email_reply_all is not None:
        updates["email_reply_all"] = bool(email_reply_all)
    if source is not None:
        updates["auto_source"] = str(source) if str(source) in SOURCES else "owner"
    if list_views is not None:
        views = _clean_views(list_views)
    elif list_view is not None:
        views = _clean_views(list_view)
    else:
        views = None
    if views is not None:
        updates["auto_list_views"] = views
        updates["auto_list_view"] = views[0] if views else ""   # legacy readers
    return updates


def save_settings(max_cases=None, source=None, list_view=None, list_views=None,
                  owners=None, owners_file=None, **email) -> dict:
    """Persist the round settings without touching the schedule (UI 'Run
    now' with edited fields). Returns the config."""
    return _store().save_config(
        _settings_updates(max_cases, source, list_view, list_views, owners, owners_file,
                          **email))


CLIENT_CANNOT_SCHEDULE = ("this PC runs Beacon as a client: scheduled rounds are started "
                          "and stopped on the Beacon server")


def configure(enabled: bool, mode: str, max_cases: Optional[int] = None,
              source=None, list_view=None, list_views=None, owners=None,
              owners_file=None, **email) -> dict:
    """Start / stop / re-cadence from the UI. Returns the new status.
    Raises ValueError for an unknown mode, on a machine other than server_host,
    for Start on a client machine, or, when starting, an unconfigured source
    (no owner name / no list view)."""
    store = _store()
    if mode not in MODES:
        raise ValueError(f"unknown mode: {mode}")
    refusal = auto_scan_refusal()
    if refusal:
        raise ValueError(refusal)
    if enabled and not can_schedule_here():
        raise ValueError(CLIENT_CANNOT_SCHEDULE)
    updates: dict = {"auto_check_enabled": bool(enabled), "auto_check_mode": mode}
    updates.update(_settings_updates(max_cases, source, list_view, list_views, owners,
                                     owners_file, **email))
    if enabled:
        target = scan_target({**store.load_config(), **updates})
        if target["error"]:
            raise ValueError(target["error"])
        updates["auto_next_run_at"] = next_run_after(
            mode, datetime.now().astimezone(), first=True).isoformat(timespec="seconds")
        updates["auto_check_host"] = _this_host()
    else:
        updates["auto_next_run_at"] = ""
    cfg = store.save_config(updates)
    if enabled:
        ensure_started()
    return status(cfg)


def run_once(trigger: str = "manual", on_start=None) -> dict:
    """Run a round now (UI 'Run now'); reschedules the next automatic one.
    on_start() fires once the round holds the run lock (see run_auto_scan)."""
    from .orchestrator import run_auto_scan, run_email_scan
    store = _store()
    cfg = store.load_config()
    target = scan_target(cfg)
    if target["error"]:
        # A misconfigured source (owners file gone, no list view): say so in
        # the status line and, for the schedule, move on to the next slot
        # instead of retrying every tick.
        updates = {"auto_last_result": f"failed: {target['error']}"}
        if cfg.get("auto_check_enabled") and trigger == "scheduled":
            updates["auto_next_run_at"] = next_run_after(
                cfg.get("auto_check_mode") or "nightly",
                datetime.now().astimezone()).isoformat(timespec="seconds")
        store.save_config(updates)
        if can_schedule_here(cfg):
            # A round that could not even start is the server's last round all
            # the same: with only the beat and an older good round on the
            # share, every PC would go on reading "Server OK".
            from . import server_health
            server_health.round_finished(store, trigger, f"failed: {target['error']}")
        return {"ok": False, "error": target["error"]}
    from . import server_health
    # The round reports itself on the share (server_health): every PC then
    # sees when the server's last round ran, and a round that never ends
    # shows as stuck instead of as a process that is "running". It reports
    # itself as running only once it holds the run lock (run_auto_scan calls
    # on_start then): a round that finds another run in its way must not
    # write over that run's activity, nor clear it when it gives up.
    records = can_schedule_here(cfg)
    began: dict = {}

    def started() -> None:
        if records:
            began["at"] = server_health.round_started(store, trigger)
        if on_start is not None:
            on_start()

    _running.set()
    busy = False
    try:
        try:
            res = run_auto_scan(store, target["owner"],
                                int(cfg.get("auto_check_max_cases") or 10),
                                trigger=trigger, list_views=target["list_views"],
                                owners=target["owners"], on_start=started)
            busy = not res.get("ok") and "already in progress" in str(res.get("error", ""))
            # The Outlook folder is an ADDITIONAL source of the same round.
            if res.get("ok") and cfg.get("email_watch_enabled"):
                res["email"] = run_email_scan(store, trigger=trigger, **email_settings(cfg))
            # Like the CLI after its owners round: retention housekeeping, but
            # only for the schedule's own rounds (Run now leaves the queue alone).
            if res.get("ok") and trigger == "scheduled":
                res["cleanup"] = _cleanup_after_round(store)
        except BaseException as e:
            if records and began:
                server_health.round_finished(store, trigger, f"failed: {type(e).__name__}: {e}",
                                             began["at"])
            raise
        # Another run held the lock: no round ran, so none is recorded. The
        # result is taken at the end, with the Outlook part in it.
        if records and not busy:
            server_health.round_finished(store, trigger, _round_result(res), began.get("at") or "")
    finally:
        _running.clear()
    if cfg.get("auto_check_enabled") and not busy:
        # (when another run held the lock the due time stays, so the next
        # tick retries instead of skipping a whole cadence)
        store.save_config({"auto_next_run_at": next_run_after(
            cfg.get("auto_check_mode") or "nightly",
            datetime.now().astimezone()).isoformat(timespec="seconds")})
    return res


def _round_result(res: dict) -> str:
    """One round's outcome in the words of auto_last_result, for the server's
    status record: "<n> case(s) run[, <m> failed]" or "failed: <why>", and
    after it the Outlook folder's part when the round had one and it did
    something: "; Outlook: <n> case(s) run[, <m> failed]" or "; Outlook
    failed: <why>". server_health.round_failed reads the failures in it as a
    round that needs a look."""
    if not res.get("ok"):
        return f"failed: {res.get('error') or 'unknown error'}"

    def ran(cases: list) -> str:
        errors = sum(1 for c in cases if c.get("mode") == "error")
        return f"{len(cases)} case(s) run" + (f", {errors} failed" if errors else "")

    text = ran(res.get("cases") or [])
    email = res.get("email")
    if isinstance(email, dict):
        if not email.get("ok"):
            # (a run that slipped in between the two parts is not a failure:
            # the folder is read again next round)
            if "already in progress" not in str(email.get("error") or ""):
                text += f"; Outlook failed: {email.get('error') or 'unknown error'}"
        elif email.get("cases"):
            text += "; Outlook: " + ran(email["cases"])
    return text


def _cleanup_after_round(store) -> dict:
    """orchestrator.cleanup_queue, never failing the round (same as the CLI)."""
    from .orchestrator import cleanup_queue
    try:
        res = cleanup_queue(store)
        print(f"[handsfree.scheduler] cleanup: {res.get('drafts_removed')} draft(s), "
              f"{res.get('log_folders_removed')} log folder(s) removed")
        return res
    except Exception as e:
        print(f"[handsfree.scheduler] cleanup skipped: {type(e).__name__}: {e}")
        return {"error": f"{type(e).__name__}: {e}"}


_REQUEST_RUN_TIMEOUT_S = 60 * 60


def run_requests() -> int:
    """Server only: serve the case requests clients left on the share
    (HandsfreeStore.request_case), oldest first, one at a time, through the
    same single-case run the page's "Analyze this case" uses on the server —
    so the live panel shows it here, and the draft (with its saved live
    history) lands in the shared queue for the requester. Returns how many
    ran. A request the run lock refuses (a round in progress) goes back to
    pending for the next tick."""
    if not can_schedule_here():
        return 0
    from . import orchestrator, server_health
    store = _store()
    ran = 0
    for req in store.pending_requests():
        case_nbr = req["case_nbr"]
        claimed = store.claim_request(case_nbr, _this_host())
        if not claimed:
            continue                       # another server took it, or withdrawn
        res = orchestrator.start_case_run(case_nbr)
        if not res.get("ok"):
            if "already in progress" in str(res.get("error", "")):
                store.unclaim_request(case_nbr)
                return ran                 # try again next tick, keep the order
            store.finish_request(case_nbr, ok=False, error=str(res.get("error") or "could not start"))
            continue
        deadline = time.time() + _REQUEST_RUN_TIMEOUT_S
        # This thread serves nothing else until the case is done: say so on
        # the share, or the missing beat would read as a server that is down.
        with server_health.busy(store, f"request {case_nbr}"):
            state = orchestrator.get_run_state()
            while state.get("status") == "running" and time.time() < deadline:
                time.sleep(1)
                state = orchestrator.get_run_state()
        details = (state.get("case_details") or {}).get(case_nbr) or {}
        draft_id = str(details.get("draft_id") or "")
        ok = state.get("status") == "done"
        error = "" if ok else str(state.get("error") or
                                  ("still running after an hour"
                                   if state.get("status") == "running"
                                   else state.get("status") or "failed"))
        rec = store.get(draft_id) if ok and draft_id else None
        if rec and rec.get("mode") == "error":
            # The run finished, but the case itself could not be read (IPS/Snowflake
            # sign-in or network): the requester must not be told it was analyzed.
            analysis = rec.get("analysis") or {}
            # The run's own last word is the reason (the AI reader did not
            # answer, ...): a stage that failed earlier on the way, an image
            # that could not be read, is not why the case ended as an error.
            # Only the fetch failure says nothing by itself ("no subject/
            # description"): there the failed stage's detail is the reason.
            why = str(analysis.get("error") or "")
            if not why or why.startswith("case fetch failed"):
                why = next((str(s.get("detail")) for s in reversed(analysis.get("stages") or [])
                            if s.get("detail")), "") or why or "case fetch failed"
            ok, error = False, f"the server could not read the case: {why}"
        store.finish_request(case_nbr, ok=ok, error=error, draft_id=draft_id)
        print(f"[handsfree.scheduler] request {case_nbr} from {req.get('requested_by') or '?'}: "
              + ("done" if ok else f"failed: {error}"))
        ran += 1
    return ran


def maybe_refresh_latest_driver(now: Optional[datetime] = None) -> bool:
    """Server only: re-read the latest released driver from the PAE Wi-Fi
    Dashboard when it is due (daily, after a failure, or when a page pressed
    "Refresh now"). Runs in the scheduler thread between requests and the
    round, holding the orchestrator's run lock: the fetch opens the same SSO
    Chrome profile as a round, which cannot be open twice. "Run now" answers
    "a run is already in progress" during the ~30-60 s fetch. Never raises;
    on failure the stored value is kept (driver_release.refresh_latest_driver).
    Returns True when a fetch was attempted."""
    if not can_schedule_here():
        return False
    try:
        from configs.global_configs import app_config
        if getattr(app_config, "driver_manager", None) is None:
            return False          # no Chrome in this process (CLI, tests)
        store = _store()
        if not is_refresh_due(store.load_config(), now):
            return False
        from .orchestrator import _run_lock
        if not _run_lock.acquire(blocking=False):
            return False          # a UI run is active: next tick
        try:
            refresh_latest_driver(store)
        finally:
            _run_lock.release()
        return True
    except Exception as e:
        print(f"[handsfree.scheduler] latest driver refresh failed: {e}")
        return False


def maybe_collect_early_warning(now: Optional[datetime] = None) -> bool:
    """Server only, setting "early_warning": bring the issue database up to
    date once a night, shortly before the nightly round (early_warning/
    collector.py). Reads Snowflake and Jira, opens no Chrome, so it needs no
    run lock. Never raises. Returns True when a collection ran."""
    if not can_schedule_here():
        return False
    try:
        if not _store().load_config().get("early_warning"):
            return False
        from .early_warning import collector
        from .early_warning.db import IssueDb
        db = IssueDb()
        if not collector.is_due(db, now.replace(tzinfo=None) if now else None):
            return False
        from . import server_health
        with server_health.busy(_store(), "collecting known issues"):
            print("[handsfree.scheduler] early warning: " + collector.summary(collector.collect(db)))
        return True
    except Exception as e:
        print(f"[handsfree.scheduler] early warning collection failed: {type(e).__name__}: {e}")
        return False


def _tick(now: Optional[datetime] = None) -> bool:
    """One scheduler tick: serve clients' case requests, refresh the latest
    released driver when due, then run the due round when this server owns
    the schedule. Returns True when anything ran."""
    ran = run_requests() > 0
    maybe_refresh_latest_driver(now)       # housekeeping: not a "run"
    maybe_collect_early_warning(now)
    cfg = _store().load_config()
    if not (cfg.get("auto_check_enabled") and cfg.get("auto_next_run_at")
            and can_schedule_here(cfg) and _runs_here(cfg)):
        return ran
    due = datetime.fromisoformat(cfg["auto_next_run_at"])
    if (now or datetime.now().astimezone()) < due:
        return ran
    run_once(trigger="scheduled")
    return True


def _beat() -> None:
    """Tell the share that this server's scheduler thread is alive (at most
    one small write a minute, server_health.seen). Only the server beats: a
    client, a server that stepped down or one whose role was taken over
    leaves the record to the machine that holds the role."""
    if can_schedule_here():
        from . import server_health
        server_health.seen(_store())


def _loop() -> None:
    while True:
        try:
            from configs.global_configs import app_config
            if not getattr(app_config, "avatarfiles_dir", None):
                time.sleep(_TICK_S)      # app still booting (set_up not run yet)
                continue
            _beat()
            _tick()
        except Exception:
            print(f"[handsfree.scheduler] tick failed:\n{traceback.format_exc()}")
        time.sleep(_TICK_S)


def ensure_started() -> None:
    """Idempotent: start the daemon thread once per process."""
    global _thread
    with _thread_lock:
        if _thread is not None and _thread.is_alive():
            return
        _thread = threading.Thread(target=_loop, daemon=True,
                                   name="handsfree-scheduler")
        _thread.start()
