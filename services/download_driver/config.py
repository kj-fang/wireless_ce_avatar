import json
import os
import re
import threading
import time

from services import anubis_share

VERSION = "1.3.1"
ZIP_COMPRESSLEVEL = 1

# Shared config lets the team-wide Anubis inbox path change later without
# rebuilding/redistributing this exe to every engineer's machine. The folders
# below are the only paths that stay hardcoded: all are read at once and the
# first one in this order that has a readable file wins. The new server comes
# first; the old share stays as a fallback so builds distributed before the
# move still resolve. DOWNLOADDRIVER_CONFIG_DIRS (os.pathsep-separated)
# replaces the list on one machine without a rebuild.
DOWNLOADDRIVER_CONFIG_DIRS = (
    r"\\DESKTOP-SRO0TH3.itwn.intel.com\Shares\[Driver]\[Anubis]\Config",
    r"\\FRANKFCY-MOBL1\DownLoadConfig",
)
DOWNLOADDRIVER_CONFIG_FILE_NAME = "downloadDriver_config.json"
SHARE_CONFIG_TIMEOUT = 5.0


def config_dirs():
    override = os.environ.get("DOWNLOADDRIVER_CONFIG_DIRS")
    return tuple(p for p in override.split(os.pathsep) if p) if override else DOWNLOADDRIVER_CONFIG_DIRS


def _read_config_file(directory):
    try:
        with open(os.path.join(directory, DOWNLOADDRIVER_CONFIG_FILE_NAME), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _read_all_dirs(timeout):
    """Read every config folder at once, giving up after `timeout` s in total so an unreachable share cannot hang the host app."""
    dirs = config_dirs()
    results = [None] * len(dirs)

    def read(index, directory):
        results[index] = _read_config_file(directory)

    threads = [threading.Thread(target=read, args=(i, d), daemon=True) for i, d in enumerate(dirs)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + timeout
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    return next((dict(r) for r in results if r), {})


def _load_share_config(timeout: float = SHARE_CONFIG_TIMEOUT) -> dict:
    """Read the shared config, signing in to the share if refused; one deadline covers reads and sign-in together."""
    deadline = time.monotonic() + timeout
    outcome = {}

    def sequence():
        found = _read_all_dirs(max(0.0, deadline - time.monotonic()))
        if not found and anubis_share.connect():
            found = _read_all_dirs(max(0.0, deadline - time.monotonic()))
        outcome["found"] = found

    worker = threading.Thread(target=sequence, daemon=True)
    worker.start()
    worker.join(timeout)
    return dict(outcome.get("found") or {})


# Precedence: env var (per-machine override) > shared config file (team-wide,
# no rebuild needed). Deliberately NO hardcoded fallback path: a guessed
# default we can't confirm is actually being watched is worse than nothing -
# archiving would silently "succeed" into a folder nobody processes, and the
# engineer would have no way to know their PDB/DDDPlayer never got archived.
# None here means "we don't know a safe inbox" and disables archiving
# entirely (see validate() and the UI's archive controls).
# Resolved on first access, not at import, so importing this package never touches the network.
# Only a found path is cached: a share that is down now (e.g. no VPN) is asked again on the next access.
# Read as config.ANUBIS_INBOX (not copied with from-import) so it can be overridden at runtime.
def __getattr__(name):
    if name == "ANUBIS_INBOX":
        value = os.environ.get("ANUBIS_INBOX") or _load_share_config().get("anubis_inbox") or None
        if value is not None:
            globals()["ANUBIS_INBOX"] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def reload_inbox():
    """Forget the cached inbox path and read the shared config again, e.g. after the user signed in to the share."""
    globals().pop("ANUBIS_INBOX", None)
    return __getattr__("ANUBIS_INBOX")


def inbox_available(timeout: float = 2 * SHARE_CONFIG_TIMEOUT) -> bool:
    """Re-read the config and check that the inbox folder answers, signing in if refused; one deadline for all of it."""
    outcome = {}

    def sequence():
        inbox = reload_inbox()
        outcome["ok"] = inbox is not None and (
            os.path.isdir(inbox) or (anubis_share.connect() and os.path.isdir(inbox)))

    worker = threading.Thread(target=sequence, daemon=True)
    worker.start()
    worker.join(timeout)
    return bool(outcome.get("ok"))


CUSTOMERS = [
    "Dell", "HP", "Asus", "Acer", "Lenovo/LCFC", "MSI", "Samsung", "LG", "Honor", "Wiko",
    "Dynabook", "Panasonic", "VAIO", "Fujitsu", "NECPC", "Pegatron", "Xiaomi", "Mechrevo",
    "Gigabyte", "CLEVO",
]
# Keeps the composed SymStore comment within Anubis' 256-char limit (minus its 40-char marker).
FIELD_LIMITS = {"customer": 40, "ticket": 40, "note": 80}

# Driver types for which archiving is offered; RLG is never archived.
ARCHIVE_DRIVER_TYPES = ("Free", "DDD")

DDDPLAYER_FILENAME = "DDDPlayer.exe"
DDDPLAYER_PRODUCT = "DDDPlayer"
# DDDPlayer.exe embeds its own build path in its PDB debug directory (RSDS), e.g.
# "D:\Jenkins\workspace\windows-wifi-driver\WIFI_DRV\78815\Source_main\...". This is
# how Anubis picks the archive key: not from the folder the user browsed to, but
# read straight from the binary itself (so it is correct regardless of local naming).
# Jenkins runs parallel builds in workspaces named WIFI_DRV@2, WIFI_DRV@3, ... so the suffix is optional.
JENKINS_BUILD_ID_RE = re.compile(rb"WIFI_DRV(?:@\d+)?\\(\d+)\\")

TARGET_SUBPATHS = {
    "RLG": {
        "WinT": r"ENG\Engineering_Data\Driver\fre_logs\WINT",
        "WinA": r"ENG\Engineering_Data\Driver\fre_logs\WINA",
        "WinU": r"ENG\Engineering_Data\Driver\fre_logs\WINU",
        "WinN": r"ENG\Engineering_Data\Driver\fre_logs\WINN",
        "WinP": r"ENG\Engineering_Data\Driver\fre_logs\WINP",
    },
    "Free": {
        "WinT": r"ENG\Engineering_Data\Driver\fre\WINT",
        "WinA": r"ENG\Engineering_Data\Driver\fre\WINA",
        "WinU": r"ENG\Engineering_Data\Driver\fre\WINU",
        "WinN": r"ENG\Engineering_Data\Driver\fre\WINN",
        "WinP": r"ENG\Engineering_Data\Driver\fre\WINP",
    },
    "DDD": {
        "WinT": r"ENG\Engineering_Data\Driver\ddd_free_logs\WINT",
        "WinA": r"ENG\Engineering_Data\Driver\ddd_free_logs\WINA",
        "WinU": r"ENG\Engineering_Data\Driver\ddd_free_logs\WINU",
        "WinN": r"ENG\Engineering_Data\Driver\ddd_free_logs\WINN",
    },
}

# Workaround for a build-server ACL quirk found empirically: the ddd_free_logs\WINx
# folder itself denies List Folder Contents (unlike fre\WINx, which allows it), but
# the architecture subfolder one level down is independently listable. This affects
# only (a) finding DDDPlayer.exe to read its build ID and (b) what Anubis is told to
# scan/archive - NOT the customer-facing ZIP, which still walks the whole WINx folder
# exactly as before (target_path is untouched for that).
DDD_ARCH_SUBFOLDER = {"WinT": "t64", "WinA": "a64", "WinU": "u64", "WinN": "n64"}
