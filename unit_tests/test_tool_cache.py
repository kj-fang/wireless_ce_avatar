import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from services.etl_parser import tool_cache


class ToolCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "share" / "tool.exe"
        self.dst = self.root / "cache" / "tool.exe"
        self.src.parent.mkdir()
        self.src.write_bytes(b"new")

    def fail_final_rename(self):
        real_rename = os.rename
        dst = str(self.dst)

        def rename(src, target):
            if target == dst and src.endswith(".new"):
                raise OSError("locked")
            return real_rename(src, target)

        return mock.patch.object(os, "rename", rename)

    def test_a_new_copy_replaces_the_old_one(self):
        self.dst.parent.mkdir()
        self.dst.write_bytes(b"old")
        tool_cache._swap_in(str(self.src), str(self.dst))
        assert self.dst.read_bytes() == b"new"
        assert sorted(p.name for p in self.dst.parent.iterdir()) == ["tool.exe"]

    def test_the_previous_copy_is_restored_when_installing_fails(self):
        self.dst.parent.mkdir()
        self.dst.write_bytes(b"old")
        with self.fail_final_rename(), self.assertRaises(OSError):
            tool_cache._swap_in(str(self.src), str(self.dst))
        assert self.dst.read_bytes() == b"old"
        assert sorted(p.name for p in self.dst.parent.iterdir()) == ["tool.exe"]

    def test_ensure_tool_still_returns_a_usable_cached_copy_after_a_failed_update(self):
        self.dst.parent.mkdir()
        self.dst.write_bytes(b"old")
        bundled = self.root / "bundled"
        bundled.mkdir()
        with self.fail_final_rename():
            path = tool_cache.ensure_tool("tool.exe", str(self.src), str(self.dst.parent), str(bundled))
        assert path == str(self.dst) and Path(path).read_bytes() == b"old"
