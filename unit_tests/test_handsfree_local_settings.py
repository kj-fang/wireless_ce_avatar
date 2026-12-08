"""This PC's Beacon settings (dry run, post backend).

Two saves at once: each save changes one of the two values and keeps the
other. Reading the current values and writing the merged ones has to be one
step: otherwise a save that read before another one wrote puts the old value
back - and the value it puts back can be "dry run off".

A folder that cannot be written: the values are copied from the shared
config the first time they are needed. When that copy cannot be stored the
PC has no values of its own, and must not post - it would otherwise follow
the shared dry run, and start posting when the server's is switched off.
"""
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from services.handsfree import local_settings as ls

SHARED = {"dry_run": False, "post_backend": "auto"}


class TestTwoSavesAtOnce(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="hf_local_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.file = Path(self.dir) / ls.FILE_NAME

    def test_a_save_keeps_the_value_it_does_not_change(self):
        with patch.object(ls, "path", return_value=self.file):
            ls.save(SHARED, {"dry_run": True})
            ls.save(SHARED, {"post_backend": "ui"})
            self.assertEqual(ls.load(SHARED), {"dry_run": True, "post_backend": "ui"})

    def test_two_partial_saves_at_once_keep_both_values(self):
        real_load = ls.load
        first_has_read, second_is_done = threading.Event(), threading.Event()

        def load_then_wait(shared):
            values = real_load(shared)
            if threading.current_thread().name == "first":
                first_has_read.set()
                # Long enough for the second save to run from start to end,
                # were it not kept out until this one has written.
                second_is_done.wait(1.0)
            return values

        def second():
            ls.save(SHARED, {"post_backend": "ui"})
            second_is_done.set()

        with patch.object(ls, "path", return_value=self.file), patch.object(ls, "load", load_then_wait):
            a = threading.Thread(name="first", target=ls.save, args=(SHARED, {"dry_run": True}))
            a.start()
            self.assertTrue(first_has_read.wait(5))
            b = threading.Thread(name="second", target=second)
            b.start()
            a.join(10)
            b.join(10)
            self.assertFalse(a.is_alive() or b.is_alive())
            self.assertEqual(real_load(SHARED), {"dry_run": True, "post_backend": "ui"})


class TestSettingsThatCannotBeStored(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="hf_local_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.file = Path(self.dir) / ls.FILE_NAME

    def test_the_first_copy_that_cannot_be_stored_is_dry_run_with_the_reason(self):
        with (patch.object(ls, "path", return_value=self.file),
              patch.object(ls, "_write", side_effect=PermissionError("folder is read-only"))):
            first = ls.load({"dry_run": True, "post_backend": "rest"})
            # The server switches its own dry run off: this PC must not follow.
            later = ls.load({"dry_run": False, "post_backend": "rest"})
        for values in (first, later):
            self.assertIs(values["dry_run"], True)
            self.assertEqual(values["post_backend"], "rest")
            self.assertIn("could not be stored", values["error"])
            self.assertIn("My settings", values["error"])
        self.assertFalse(self.file.exists())

    def test_the_page_and_an_approval_are_told(self):
        with (patch.object(ls, "path", return_value=self.file),
              patch.object(ls, "uses_local", return_value=True),
              patch.object(ls, "_write", side_effect=PermissionError("folder is read-only"))):
            cfg = ls.effective_config(None, {"dry_run": False, "post_backend": "auto", "owner_name": "Ann"})
        self.assertIs(cfg["dry_run"], True)
        self.assertEqual((cfg["settings_scope"], cfg["owner_name"]), ("pc", "Ann"))
        self.assertIn("could not be stored", cfg["local_settings_error"])

    def test_once_it_can_be_stored_the_values_are_this_pcs_own(self):
        with patch.object(ls, "path", return_value=self.file):
            with patch.object(ls, "_write", side_effect=PermissionError("folder is read-only")):
                ls.load({"dry_run": True, "post_backend": "auto"})
            stored = ls.load({"dry_run": True, "post_backend": "auto"})
            after_the_server_changed = ls.load({"dry_run": False, "post_backend": "auto"})
        self.assertEqual(stored, {"dry_run": True, "post_backend": "auto"})
        self.assertEqual(after_the_server_changed, {"dry_run": True, "post_backend": "auto"})


if __name__ == "__main__":
    unittest.main()
