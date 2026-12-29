from __future__ import annotations

import json
import os
from pathlib import Path


def settings_path() -> Path:
    from . import local_settings
    local_path = local_settings.path()
    if local_path is None:
        raise OSError("no local folder for analysis mode settings")
    return local_path.with_name("handsfree_analysis_mode.json")


def default_paths() -> dict:
    base = Path.home() / "OneDrive - Intel Corporation" / "Documents" / "avatar" / "handsfree"
    return {name: str(base / name) for name in ("handsfree", "gather", "investigation")}


def load() -> dict:
    try:
        path = settings_path()
    except OSError:
        return {"mode": "handsfree", "paths": default_paths()}
    if not path.exists():
        return {"mode": "handsfree", "paths": default_paths()}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("mode") not in ("handsfree", "robot"):
        raise ValueError("invalid analysis mode settings")
    paths = data.get("paths")
    if not isinstance(paths, dict) or any(not isinstance(paths.get(name), str) or not paths[name].strip()
                                          for name in ("handsfree", "gather", "investigation")):
        raise ValueError("invalid analysis mode paths")
    return {"mode": data["mode"], "paths": paths}


def switch(mode: str) -> dict:
    if mode not in ("handsfree", "robot"):
        raise ValueError("invalid analysis mode")
    from . import investigation_parallel, orchestrator
    if not orchestrator._run_lock.acquire(blocking=False):
        raise RuntimeError("An analysis is running; wait until it finishes.")
    try:
        with investigation_parallel._RUNNING_LOCK:
            if investigation_parallel._RUNNING:
                raise RuntimeError("A Robot analysis is running; wait until it finishes.")
            settings = load()
            settings["mode"] = mode
            path = settings_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            from .queue import _atomic_write
            _atomic_write(path, json.dumps(settings, indent=2))
            return settings
    finally:
        orchestrator._run_lock.release()


class RobotStore:
    _LOCAL_METHODS = frozenset({"is_processed", "ledger_entry", "mark_skipped", "mark_customer_update",
                                "record_skipped"})

    def __init__(self, shared, root: str):
        from .queue import HandsfreeStore
        self._shared = shared
        self._local = HandsfreeStore(Path(root) / "robot_mode")
        self.root = self._local.root
        self._state_path = self.root / "robot_scan_state.json"

    def __getattr__(self, name):
        return getattr(self._local if name in self._LOCAL_METHODS else self._shared, name)

    def load_config(self) -> dict:
        config = dict(self._shared.load_config())
        config.update({"auto_last_scan_by_owner": {}, "auto_last_scan_at": "", "auto_last_result": "",
                       "email_last_scan_at": "", "email_last_result": ""})
        if self._state_path.exists():
            state = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                raise ValueError("invalid Robot scan state")
            config.update(state)
        return config

    def save_config(self, updates: dict) -> dict:
        from .queue import _atomic_write
        state = {}
        if self._state_path.exists():
            state = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                raise ValueError("invalid Robot scan state")
        state.update(updates)
        _atomic_write(self._state_path, json.dumps(state, indent=2))
        return self.load_config()


def store_for_mode(store, settings: dict):
    if settings["mode"] != "robot" or isinstance(store, RobotStore):
        return store
    return RobotStore(store, settings["paths"]["handsfree"])


def environment_for_mode(mode: str, environ, paths: dict) -> dict:
    result = dict(environ)
    if mode == "handsfree":
        for key in ("AVATAR_INVESTIGATION_PARALLEL", "AVATAR_INVESTIGATION_ONLY",
                    "AVATAR_INVESTIGATION_TEST_ANY_AUTHOR"):
            result.pop(key, None)
    if mode == "robot":
        result.update({
            "INTELAVATAR_HANDSFREE_ROLE": "server",
            "INTELAVATAR_HANDSFREE_DIR": str(paths["handsfree"]),
            "INTELAVATAR_GATHER_DIR": str(paths["gather"]),
            "INTELAVATAR_GATHER_DIR_BKUP": str(paths["gather"]),
            "AVATAR_INVESTIGATION_PARALLEL": "1",
            "AVATAR_INVESTIGATION_ONLY": "1",
            "AVATAR_INVESTIGATION_TEST_ANY_AUTHOR": "1",
            "AVATAR_INVESTIGATION_DIR": str(paths["investigation"]),
        })
    return result