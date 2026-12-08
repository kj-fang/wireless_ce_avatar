"""
This PC's own Beacon settings.

Two settings take effect on the PC where Approve is pressed, not on the
server that analyzed the case: dry_run (does an approval post to IPS) and
post_backend (how it posts). On every PC that is not the Beacon server they
are kept in a small local file, so each reviewer decides them for their own
approvals and cannot change anybody else's. Everything else in the config is
the server's and stays in the shared config.json.

The Beacon server has no local file: its own values are the shared ones
(its approvals and its auto-posted first responses read the shared config,
as before).

The first time a PC needs its values they are copied from the shared config
as it is at that moment, then the two are independent: an upgrade never
turns a PC that could not post into one that can. A local file that exists
but cannot be read, or one that could not be written the first time, counts
as dry run until the values are saved: without a file of its own the PC
would follow the shared dry run, and start posting the day the server's is
switched off.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Optional

LOCAL_KEYS = ("dry_run", "post_backend")
POST_BACKENDS = ("rest", "ui", "auto")
FILE_NAME = "handsfree_local.json"

# Re-entrant: save() holds it over its read (load) and its write, so two
# partial saves cannot each merge into the values the other is about to replace.
_LOCK = threading.RLock()


def uses_local(shared: Optional[dict] = None) -> bool:
    """True on every PC but the Beacon server (a client, a server start that
    stepped down, a server whose role was taken over). `shared` is the
    shared config when the caller has it (saves a read)."""
    from . import scheduler
    return not scheduler.can_schedule_here(shared)


def path() -> Optional[Path]:
    """The local file, or None when this process has no local folder (a
    script or a test that never set one up)."""
    try:
        from configs.global_configs import app_config
        base = getattr(app_config, "avatarfiles_dir", None)
    except Exception:
        base = None
    return Path(base) / FILE_NAME if base else None


def _clean(values: dict, fallback: dict) -> dict:
    backend = str(values.get("post_backend", fallback.get("post_backend")) or "auto").lower()
    return {
        "dry_run": bool(values.get("dry_run", fallback.get("dry_run", False))),
        "post_backend": backend if backend in POST_BACKENDS else "auto",
    }


def _shared_values(shared: dict) -> dict:
    return _clean({}, shared)


def _write(p: Path, values: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(values, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def load(shared: dict) -> dict:
    """This PC's {dry_run, post_backend}; `shared` is the shared config (the
    seed of a PC that has no values yet). A file that cannot be read, or
    that could not be written when it was first needed, adds "error" and
    reads as dry run."""
    p = path()
    seed = _shared_values(shared)
    if p is None:
        return seed                       # nowhere to keep them: as the shared config
    with _LOCK:
        if not p.exists():
            try:
                _write(p, seed)
            except OSError as e:
                # Nothing is stored, so these are not this PC's values yet:
                # handed out as if they were, they would follow the shared
                # config on every load - and turn dry run off here when the
                # server turns its own off.
                print(f"[handsfree.local] could not save this PC's settings ({p}): {e}")
                return {**seed, "dry_run": True,
                        "error": (f"this PC's Beacon settings could not be stored ({p.name}: {e}) - "
                                  "posting is off until they are saved in My settings")}
            return seed
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("not a JSON object")
        except (OSError, ValueError) as e:
            return {**seed, "dry_run": True,
                    "error": (f"this PC's Beacon settings could not be read ({p.name}: {e}) - "
                              "posting is off until they are saved again in My settings")}
        return _clean(data, seed)


def save(shared: dict, updates: dict) -> dict:
    """Store this PC's values for the keys in `updates` (others kept)."""
    p = path()
    with _LOCK:
        # Read, merge and write as one step: a save of dry_run and a save of
        # post_backend at the same moment must each see the other's value.
        current = {k: v for k, v in load(shared).items() if k in LOCAL_KEYS}
        merged = _clean({**current, **{k: v for k, v in (updates or {}).items() if k in LOCAL_KEYS}},
                        current)
        if p is None:
            raise OSError("this PC has no local folder to keep its Beacon settings in")
        _write(p, merged)
    return merged


def effective_config(store, shared: Optional[dict] = None) -> dict:
    """The config as it applies on THIS PC: the shared config, with dry_run
    and post_backend replaced by this PC's own values unless this PC is the
    Beacon server. `settings_scope` says which it is ("pc" / "server")."""
    cfg = dict(shared if shared is not None else store.load_config())
    from .queue import CONFIG_UNREADABLE
    if cfg.get(CONFIG_UNREADABLE):
        # The defaults stand in for the shared settings: nobody knows right
        # now whether this PC is the server or what its dry run is. Nothing
        # posts on a guess, and no local file is seeded from the defaults.
        cfg["dry_run"] = True
        cfg["settings_scope"] = "pc"
        cfg["local_settings_error"] = (
            f"the shared Beacon settings could not be read ({cfg[CONFIG_UNREADABLE]}) - "
            "posting is off until they can be read again")
        return cfg
    if not uses_local(cfg):
        cfg["settings_scope"] = "server"
        return cfg
    mine = load(cfg)
    cfg.update({k: mine[k] for k in LOCAL_KEYS})
    cfg["settings_scope"] = "pc"
    if mine.get("error"):
        cfg["local_settings_error"] = mine["error"]
    return cfg
