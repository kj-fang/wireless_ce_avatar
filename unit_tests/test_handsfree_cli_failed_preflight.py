"""A scheduled CLI round that fails before it starts is the server's trouble.

The Task Scheduler wrapper (tools/handsfree_server_run.py) checks the sign-in
before the round. When that fails, no round starts - and nothing wrote the
server's status record, so every other PC kept reading the last round that
worked as "Server OK" for up to a day. The failure is now recorded as the
server's last round. A run that stepped aside on purpose (the Beacon page
schedules the rounds, or another machine is the server) records nothing.
"""
import importlib.util
import shutil
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services.handsfree import cli as cli_mod
from services.handsfree import server_health as health
from services.handsfree.queue import HandsfreeStore

REPO = Path(__file__).resolve().parents[1]
HERE = socket.gethostname()


class _Server(unittest.TestCase):
    """A sandbox share on which this machine is the registered server and its
    last CLI round went well."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="hf_preflight_"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.store = HandsfreeStore(self.dir / "share")
        self.store.save_config({"server_host": HERE})
        for name, value in (("_owed", dict(health._owed)), ("_written", set(health._written)),
                            ("_last_beat", health._last_beat)):
            self.addCleanup(setattr, health, name, value)
        patcher = patch.object(cli_mod, "_store", lambda: self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        with health.round_run(self.store, "cli", runner="cli") as outcome:
            outcome["result"] = "9 owner(s) checked"

    def _verdict(self) -> dict:
        return health.assess(self.store.load_config(), health.read(self.store))


class TestTheCliRecordsARoundThatDidNotStart(_Server):
    def test_on_the_server_it_becomes_the_last_round_and_needs_a_look(self):
        self.assertEqual(self._verdict()["level"], "ok")
        rc = cli_mod.main(["--report-failure", "Salesforce/esft sign-in did not complete on the server"])
        self.assertEqual(rc, 0)
        rec = health.read(self.store)
        self.assertEqual(rec["round_result"], "failed: Salesforce/esft sign-in did not complete on the server")
        self.assertEqual((rec["round_trigger"], rec["round_runner"], rec["busy"]), ("cli", "cli", ""))
        verdict = self._verdict()
        self.assertEqual(verdict["level"], "warn")
        self.assertIn("sign-in did not complete", verdict["label"])

    def test_another_machine_is_the_server_nothing_is_written(self):
        self.store.save_config({"server_host": "some-other-box"})
        before = health.read(self.store)
        self.assertEqual(cli_mod.main(["--report-failure", "sign-in failed"]), cli_mod.EXIT_NOT_THE_SERVER)
        self.assertEqual(health.read(self.store), before)

    def test_nobody_is_registered_nothing_is_written(self):
        self.store.save_config({"server_host": ""})
        before = health.read(self.store)
        self.assertEqual(cli_mod.main(["--report-failure", "sign-in failed"]), cli_mod.EXIT_NOT_THE_SERVER)
        self.assertEqual(health.read(self.store), before)

    def test_the_beacon_page_schedules_the_rounds_here_nothing_is_written(self):
        self.store.save_config({"auto_check_enabled": True, "auto_check_host": HERE})
        before = health.read(self.store)
        self.assertEqual(cli_mod.main(["--report-failure", "sign-in failed"]), cli_mod.EXIT_SCHEDULED_IN_APP)
        self.assertEqual(health.read(self.store), before)

    def test_an_owners_file_with_no_owner_is_recorded_by_the_round_itself(self):
        owners = self.dir / "owners.txt"
        owners.write_text("# nobody yet\n", encoding="utf-8")
        self.assertEqual(cli_mod.main(["--owners-file", str(owners), "--once"]), 2)
        self.assertEqual(health.read(self.store)["round_result"], "failed: owner list is empty")

    def test_services_that_do_not_start_are_recorded(self):
        owners = self.dir / "owners.txt"
        owners.write_text("Ann\n", encoding="utf-8")
        with patch.object(cli_mod, "_initialize_services", side_effect=RuntimeError("no Chrome")):
            with self.assertRaises(RuntimeError):
                cli_mod.main(["--owners-file", str(owners), "--once"])
        self.assertEqual(health.read(self.store)["round_result"],
                         "failed: analysis services did not start: RuntimeError: no Chrome")
        self.assertEqual(self._verdict()["level"], "warn")


class TestTheScheduledWrapperReportsItsFailedPreflights(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="hf_wrapper_"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        spec = importlib.util.spec_from_file_location(
            "handsfree_server_run_preflight", REPO / "tools" / "handsfree_server_run.py")
        self.wrapper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.wrapper)
        self.calls: list = []
        self.answers: dict = {}

        def fake_cli(log, *args):
            self.calls.append(args)
            return self.answers.get(args[0], 0)

        self.wrapper._cli = fake_cli
        self.wrapper._log_dir = lambda: self.dir / "logs"
        self.owners = self.dir / "owners.txt"
        self.owners.write_text("Ann\n", encoding="utf-8")

    def _run(self, owners=None) -> int:
        with patch("builtins.print"):
            return self.wrapper.main(["--owners-file", str(owners or self.owners)])

    def _reported(self) -> list:
        return [args[1] for args in self.calls if args[0] == "--report-failure"]

    def test_a_sign_in_that_fails_twice_is_reported_to_the_share(self):
        self.answers.update({"--sso-check": 1, "--sso-refresh": 1})
        self.assertEqual(self._run(), 2)
        self.assertEqual([args[0] for args in self.calls],
                         ["--schedule-check", "--sso-check", "--sso-refresh", "--report-failure"])
        (reason,) = self._reported()
        self.assertIn("sign-in did not complete", reason)
        self.assertIn("--sso-login", reason)
        self.assertNotIn("see the log", reason)          # the server's log is not the other PCs' to read
        self.assertIn("SIGN-IN FAILED", (self.dir / "logs" / "last_status.txt").read_text(encoding="utf-8"))

    def test_a_sign_in_the_refresh_repaired_runs_the_round_and_reports_nothing(self):
        self.answers.update({"--sso-check": 1})
        self.assertEqual(self._run(), 0)
        self.assertEqual(self._reported(), [])

    def test_an_owners_file_that_is_gone_is_reported(self):
        self.assertEqual(self._run(self.dir / "no_such_owners.txt"), 3)
        (reason,) = self._reported()
        self.assertIn("owners file not found", reason)

    def test_a_run_that_stepped_aside_reports_nothing(self):
        for answer, code in ((3, 4), (5, 5)):
            self.calls.clear()
            self.answers.update({"--schedule-check": answer})
            self.assertEqual(self._run(), code)
            self.assertEqual(self._reported(), [])

    def test_a_round_that_ran_reports_nothing_it_records_itself(self):
        for scan_rc in (0, 1):
            self.calls.clear()
            self.answers.update({"--owners-file": scan_rc})
            self.assertEqual(self._run(), scan_rc)
            self.assertEqual(self._reported(), [])


if __name__ == "__main__":
    unittest.main()
