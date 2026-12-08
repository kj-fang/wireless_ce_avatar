"""The server's status record is written by two processes on one machine.

The Beacon app beats once a minute (also with its schedule off), and a CLI
round reports its start and its end. Each write reads the record, changes a
few fields and writes it back. That has to be one step across processes: a
beat that read "busy: round" just before the CLI wrote the round's end would
otherwise put the round back as running, and its result away - a finished
round that reads as stuck.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from services.handsfree import queue as queue_mod
from services.handsfree import server_health as health

REPO = str(Path(__file__).resolve().parents[1])

# A CLI round's last write, in a process of its own: it says when it is about
# to write (the marker file), then records the round's end.
_CLI_ROUND_END = """
import pathlib, sys
sys.path.insert(0, sys.argv[1])
from services.handsfree import server_health as health

class Store:
    root = sys.argv[2]

pathlib.Path(sys.argv[3]).write_text("writing", encoding="utf-8")
health.round_finished(Store, "cli", "2 case(s) run", "2026-12-08T10:00:00+08:00", runner="cli")
"""


class _Store:
    def __init__(self, root):
        self.root = root


class _Record(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="hf_health_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.store = _Store(self.dir)
        self.file = Path(self.dir) / health.FILE_NAME
        self.lock = Path(str(self.file) + ".lock")
        self.key = str(self.file)
        for name, value in (("_owed", dict(health._owed)), ("_written", set(health._written)),
                            ("_last_beat", health._last_beat)):
            self.addCleanup(setattr, health, name, value)
        health._owed.pop(self.key, None)

    def _put(self, **fields):
        self.file.write_text(json.dumps({"host": socket.gethostname(), "pid": 1, "runner": "cli",
                                         "seen_at": "2026-12-08T10:00:00+08:00", **fields}),
                             encoding="utf-8")

    def _read(self) -> dict:
        return json.loads(self.file.read_text(encoding="utf-8"))


class TestOneStepAcrossProcesses(_Record):
    def test_the_lock_file_is_held_over_the_read_and_the_write(self):
        self._put(busy="")
        held = {}
        real_base, real_write = health._base, queue_mod._atomic_write

        def base(path):
            held["read"] = self.lock.exists()
            return real_base(path)

        def write(path, text, **kw):
            held["write"] = self.lock.exists()
            return real_write(path, text, **kw)

        with patch.object(health, "_base", base), patch.object(queue_mod, "_atomic_write", write):
            health._write(self.store, {"busy": "request 01000040"}, "app")
        self.assertEqual(held, {"read": True, "write": True})
        self.assertFalse(self.lock.exists())
        self.assertEqual(self._read()["busy"], "request 01000040")

    def test_a_record_another_process_is_writing_is_left_alone_and_the_change_is_owed(self):
        self._put(busy="", round_result="1 case(s) run")
        before = self.file.read_text(encoding="utf-8")
        self.lock.write_text("", encoding="utf-8")            # another process, mid-write
        with patch.object(health, "LOCK_WAIT_S", 0.3):
            health._write(self.store, {"busy": "request 01000041"}, "app")
        self.assertEqual(self.file.read_text(encoding="utf-8"), before)
        self.assertEqual(health._owed.get(self.key), {"busy": "request 01000041"})
        self.lock.unlink()                                    # it has finished
        health._write(self.store, {}, "app")                  # the next beat
        self.assertEqual(self._read()["busy"], "request 01000041")
        self.assertEqual(self._read()["round_result"], "1 case(s) run")
        self.assertNotIn(self.key, health._owed)

    def test_a_beat_does_not_put_back_the_round_a_cli_process_just_ended(self):
        """The app's beat has read the record (a CLI round is running) when
        the CLI process writes the round's end."""
        self._put(busy="round", busy_since="2026-12-08T10:00:00+08:00", busy_pid=os.getpid())
        health._written.add(self.key)            # the app has been beating: not its first write
        marker = Path(self.dir) / "cli_is_writing"
        real_base = health._base
        cli = {}

        def base_then_the_cli_ends_its_round(path):
            record = real_base(path)
            if "proc" not in cli:
                cli["proc"] = subprocess.Popen(
                    [sys.executable, "-c", _CLI_ROUND_END, REPO, self.dir, str(marker)],
                    env={**os.environ, "PYTHONIOENCODING": "utf-8"})
                deadline = time.monotonic() + 30
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                time.sleep(1.0)                  # time for its write, were nothing in its way
            return record

        with patch.object(health, "_base", base_then_the_cli_ends_its_round):
            health._write(self.store, {}, "app")
        self.assertEqual(cli["proc"].wait(60), 0)
        final = self._read()
        self.assertEqual((final.get("busy"), final.get("round_result")), ("", "2 case(s) run"))
        self.assertEqual(final.get("round_trigger"), "cli")
        self.assertFalse(self.lock.exists())


class TestAnActivityBelongsToItsProcess(_Record):
    """The Beacon app and a CLI round are two processes on one server. What
    the record says is running is dropped only when the process that reported
    it has ended - not because another process writes for the first time."""

    def setUp(self):
        super().setUp()
        health._written.discard(self.key)        # a process that has not written yet

    def _other_process(self) -> subprocess.Popen:
        proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                stdin=subprocess.PIPE)

        def end():
            proc.kill()
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            proc.wait(10)

        self.addCleanup(end)
        return proc

    def _activity(self) -> tuple:
        rec = self._read()
        return rec.get("busy"), rec.get("busy_since"), rec.get("busy_pid")

    def test_the_app_starting_keeps_the_round_a_cli_process_is_running(self):
        cli = self._other_process()
        since = health._now_iso()
        self._put(pid=cli.pid, busy="round", busy_since=since, busy_pid=cli.pid)
        health._write(self.store, {}, "app")                  # the app's first beat
        self.assertEqual(self._activity(), ("round", since, cli.pid))
        self.assertEqual((self._read()["pid"], self._read()["runner"]), (os.getpid(), "app"))
        health._write(self.store, {}, "app")                  # and the ones after it
        self.assertEqual(self._activity(), ("round", since, cli.pid))
        cli.communicate(b"")                                  # the CLI process is killed mid-round
        health._write(self.store, {}, "app")
        self.assertEqual(self._activity(), ("", "", None))
        self.assertNotIn("busy_pid", self._read())

    def test_a_record_from_before_busy_pid_belongs_to_its_last_writer(self):
        cli = self._other_process()
        since = health._now_iso()
        self._put(pid=cli.pid, busy="round", busy_since=since)
        health._write(self.store, {}, "app")                  # the app's first beat
        # The beat made the app the last writer: the activity is still the CLI's.
        self.assertEqual(self._read()["pid"], os.getpid())
        self.assertEqual(self._activity(), ("round", since, cli.pid))
        health._write(self.store, {}, "app")
        self.assertEqual(self._activity(), ("round", since, cli.pid))
        cli.communicate(b"")                                  # the CLI process ends without a word
        health._write(self.store, {}, "app")
        self.assertEqual(self._activity(), ("", "", None))
        self.assertNotIn("busy_pid", self._read())

    def test_a_legacy_activity_of_a_process_that_has_ended_is_dropped_at_once(self):
        gone = self._other_process()
        since = health._now_iso()
        gone.communicate(b"")
        self._put(pid=gone.pid, busy="round", busy_since=since, round_result="1 case(s) run")
        health._written.add(self.key)                         # not this process's first write
        health._write(self.store, {}, "app")
        self.assertEqual(self._activity(), ("", "", None))
        self.assertEqual(self._read()["round_result"], "1 case(s) run")

    def test_a_pid_given_to_a_later_process_is_not_the_owner(self):
        later = self._other_process()            # born today, the activity began days ago
        self._put(pid=later.pid, busy="round", busy_since="2026-12-01T10:00:00+08:00", busy_pid=later.pid)
        health._write(self.store, {}, "app")
        self.assertEqual(self._activity(), ("", "", None))

    def test_this_process_records_its_own_activity_and_keeps_it(self):
        # Its own pid in a record it never wrote: a process before this one.
        self._put(pid=os.getpid(), busy="round", busy_since="2026-12-05T10:00:00+08:00",
                  busy_pid=os.getpid(), round_result="1 case(s) run")
        health._write(self.store, {}, "app")
        self.assertEqual(self._activity(), ("", "", None))
        self.assertEqual(self._read()["round_result"], "1 case(s) run")
        health._write(self.store, {"busy": "request 01000042", "busy_since": "x"}, "app")
        self.assertEqual(self._activity(), ("request 01000042", "x", os.getpid()))
        health._write(self.store, {}, "app")
        self.assertEqual(self._activity(), ("request 01000042", "x", os.getpid()))
        health._write(self.store, {"busy": "", "busy_since": ""}, "app")
        self.assertNotIn("busy_pid", self._read())

    def test_a_process_that_cannot_be_looked_at_keeps_its_activity(self):
        import psutil
        cli = self._other_process()
        since = health._now_iso()
        self._put(pid=cli.pid, busy="round", busy_since=since, busy_pid=cli.pid)
        with patch.object(psutil, "Process", side_effect=psutil.AccessDenied(cli.pid)):
            health._write(self.store, {}, "app")
        self.assertEqual(self._activity(), ("round", since, cli.pid))


class TestTheRoundsAreTheCliS(_Record):
    """A server whose rounds the CLI runs (Task Scheduler), with the Beacon
    app open and its own schedule off: the app's beat is the last write, the
    round is still the CLI's."""

    def _verdict(self, enabled=False) -> dict:
        cfg = {"server_host": socket.gethostname(), "auto_check_enabled": enabled,
               "auto_check_host": socket.gethostname()}
        return health.assess(cfg, self._read())

    def test_the_apps_beat_after_a_cli_round_leaves_the_round_the_clis(self):
        with health.round_run(self.store, "cli", runner="cli") as outcome:
            outcome["result"] = "9 owner(s) checked"
        after_round = self._verdict()
        health._write(self.store, {}, "app")                  # the app's next beat
        rec = self._read()
        self.assertEqual((rec["runner"], rec["round_runner"], rec["round_trigger"]), ("app", "cli", "cli"))
        after_beat = self._verdict()
        self.assertEqual((after_round["level"], after_beat["level"]), ("ok", "ok"))
        self.assertEqual(after_beat["label"], after_round["label"])
        self.assertIn("(CLI rounds)", after_beat["label"])
        self.assertNotIn("OFF", after_beat["label"])

    def test_a_failed_cli_round_still_needs_a_look_after_the_beat(self):
        with health.round_run(self.store, "cli", runner="cli") as outcome:
            outcome["result"] = "2 case(s) run, 2 failed"
        health._write(self.store, {}, "app")
        verdict = self._verdict()
        self.assertEqual(verdict["level"], "warn")
        self.assertIn("2 failed", verdict["label"])

    def test_a_round_the_app_ran_with_its_schedule_off_is_still_off(self):
        started = health.round_started(self.store, "manual")
        health.round_finished(self.store, "manual", "1 case(s) run", started)
        self.assertEqual(self._read()["round_runner"], "app")
        verdict = self._verdict()
        self.assertEqual(verdict["level"], "warn")
        self.assertIn("automatic analysis is OFF", verdict["label"])


if __name__ == "__main__":
    unittest.main()
