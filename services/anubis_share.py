"""Temporary SMB sign-in to the Anubis share, for machines whose Windows account cannot read it.

Callers read the share first and only call connect() after a refusal. The account comes from
keys.py (anubis_share_user / anubis_share_passwd); without it connect() does nothing.
"""
import logging
import threading

from configs.global_configs import app_config

log = logging.getLogger(__name__)

ANUBIS_SHARE = r"\\DESKTOP-SRO0TH3.itwn.intel.com\Shares"

_SESSION_CONFLICT = 1219  # already signed in to this host as someone else: keep that session
# Retrying a wrong password can lock the service account for everyone, so these are tried once per process.
_AUTH_REFUSED = {5, 86, 1326, 1331, 1909, 1330}

_lock = threading.Lock()
_connected = False
_refused = False


def _credentials():
    key = getattr(app_config, "key", None)
    user = getattr(key, "anubis_share_user", None)
    password = getattr(key, "anubis_share_passwd", None)
    return (user, password) if isinstance(user, str) and isinstance(password, str) and user and password else None


def connect():
    """Open a temporary session to the Anubis host with the keys.py account; True if one is open."""
    global _connected, _refused
    with _lock:
        if _connected:
            return True
        credentials = _credentials()
        if credentials is None or _refused:
            return False
        try:
            import pywintypes
            import win32netcon
            import win32wnet
        except ImportError:
            return False

        resource = win32wnet.NETRESOURCE()
        resource.dwType = win32netcon.RESOURCETYPE_DISK
        resource.lpRemoteName = ANUBIS_SHARE
        user, password = credentials
        try:
            win32wnet.WNetAddConnection2(resource, password, user, 0)  # 0: this session only, nothing saved
        except pywintypes.error as exc:
            if exc.winerror == _SESSION_CONFLICT:
                _connected = True
                return True
            _refused = exc.winerror in _AUTH_REFUSED
            log.warning("Anubis share sign-in failed (error %s)", exc.winerror)
            return False
        _connected = True
        log.info("Signed in to the Anubis share with the keys.py account")
        return True
