"""This PC's Beacon settings (dry run, post backend): two saves at once.

Each save changes one of the two values and keeps the other. Reading the
current values and writing the merged ones has to be one step: otherwise a
save that read before another one wrote puts the old value back - and the
value it puts back can be "dry run off".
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


if __name__ == "__main__":
    unittest.main()
