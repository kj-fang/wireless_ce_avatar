"""Shared helpers for the download_driver tests (plain unittest; run with: python -m unittest discover -s unit_tests)."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from blueprints.download_driver.core import config

# Resolve the inbox up front so no test ever reads the shared config over the network.
vars(config).setdefault("ANUBIS_INBOX", None)


def dddplayer_bytes(build_id):
    return b"xx WIFI_DRV\\" + str(build_id).encode() + b"\\Source_main\\ yy"


def free_ticket(**kw):
    ticket = {"target_path": "x", "build_version": "bv", "customer": "Dell", "ticket": "", "note": ""}
    ticket.update(kw)
    return ticket


class DDTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)

    def patch(self, target, name, value):
        """Replace target.name for the rest of the test."""
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def make_inbox(self):
        inbox = self.tmp_path / "inbox"
        inbox.mkdir()
        self.patch(config, "ANUBIS_INBOX", str(inbox))
        return inbox

    def make_tree(self, name, files):
        """Create tmp/<name> holding the given files (relative path -> bytes); returns its path."""
        root = self.tmp_path / name
        root.mkdir(parents=True)
        for rel, data in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return str(root)

    def build_layout(self, driver_type, win_type, files, name="build"):
        """Create tmp/<name>/<TARGET_SUBPATH>/<files>; returns (base_path, target_path)."""
        base = self.tmp_path / name
        target = base / config.TARGET_SUBPATHS[driver_type][win_type]
        for rel, data in files.items():
            path = target / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        target.mkdir(parents=True, exist_ok=True)
        return str(base), str(target)
