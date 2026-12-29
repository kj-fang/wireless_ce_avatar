import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from services.chatbot.engine.system import AgentCapabilityPolicy
from services.handsfree import investigation_parallel
from services.handsfree.investigation_logsource import LogCapture
from services.handsfree.runner import CaseAnalysis, HandsfreeRunner


class TestModeEnvironment(unittest.TestCase):
    def test_normal_mode_preserves_environment_and_robot_uses_test_paths(self):
        from services.handsfree.analysis_mode import environment_for_mode

        original = {"INTELAVATAR_GATHER_DIR": "original", "OTHER": "unchanged"}
        paths = {"investigation": "robot-investigation", "gather": "robot-gather",
                 "handsfree": "robot-handsfree"}
        self.assertEqual(environment_for_mode("handsfree", original, paths), original)
        robot = environment_for_mode("robot", original, paths)
        self.assertEqual(robot["AVATAR_INVESTIGATION_PARALLEL"], "1")
        self.assertEqual(robot["AVATAR_INVESTIGATION_ONLY"], "1")
        self.assertEqual(robot["AVATAR_INVESTIGATION_TEST_ANY_AUTHOR"], "1")
        self.assertEqual(robot["AVATAR_INVESTIGATION_DIR"], "robot-investigation")
        self.assertEqual(robot["INTELAVATAR_GATHER_DIR"], "robot-gather")
        self.assertEqual(original["INTELAVATAR_GATHER_DIR"], "original")

    def test_normal_mode_disables_robot_flags_without_changing_original(self):
        from services.handsfree.analysis_mode import environment_for_mode
        original = {"AVATAR_INVESTIGATION_PARALLEL": "1", "AVATAR_INVESTIGATION_ONLY": "1",
                    "AVATAR_INVESTIGATION_TEST_ANY_AUTHOR": "1", "INTELAVATAR_GATHER_DIR": "normal"}
        result = environment_for_mode("handsfree", original, {})
        self.assertEqual(result, {"INTELAVATAR_GATHER_DIR": "normal"})
        self.assertEqual(original["AVATAR_INVESTIGATION_ONLY"], "1")

    def test_switch_persists_and_refuses_either_kind_of_active_work(self):
        from services.handsfree import analysis_mode, orchestrator
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(analysis_mode, "settings_path", return_value=Path(temp) / "mode.json"):
            self.assertEqual(analysis_mode.load()["mode"], "handsfree")
            self.assertEqual(analysis_mode.switch("robot")["mode"], "robot")
            self.assertEqual(analysis_mode.load()["mode"], "robot")
            with orchestrator._run_lock:
                with self.assertRaises(RuntimeError):
                    analysis_mode.switch("handsfree")
            with investigation_parallel._RUNNING_LOCK:
                investigation_parallel._RUNNING.add("test-case")
            try:
                with self.assertRaises(RuntimeError):
                    analysis_mode.switch("handsfree")
            finally:
                with investigation_parallel._RUNNING_LOCK:
                    investigation_parallel._RUNNING.discard("test-case")
            self.assertEqual(analysis_mode.load()["mode"], "robot")
            self.assertEqual(analysis_mode.switch("handsfree")["mode"], "handsfree")

    def test_robot_case_fetch_uses_test_gather_and_skips_normal_analysis(self):
        from services.handsfree.analysis_mode import environment_for_mode
        with tempfile.TemporaryDirectory() as temp:
            paths = {"handsfree": str(Path(temp) / "handsfree"), "gather": str(Path(temp) / "gather"),
                     "investigation": str(Path(temp) / "investigation")}
            runner = HandsfreeRunner()
            runner._analysis_environment = environment_for_mode("robot", {}, paths)
            case = SimpleNamespace(id="case-id", subject="subject", description="description",
                                   subcategory="Wi-Fi", wifi_or_bt="wifi", source="email",
                                   env_detail={}, comments=[], attachment_list=[], case_download_dir="original")
            with patch("services.case_info_service.CaseService.process_case", return_value=case) as fetch, \
                    patch.object(runner, "_start_investigation_parallel"):
                result = runner.analyze_case("01090001")
            self.assertEqual(result.mode, "investigation_only")
            self.assertEqual(fetch.call_args.kwargs["download_root"], paths["gather"])

    def test_robot_failure_never_enqueues_or_posts_a_normal_draft(self):
        from services.handsfree import analysis_mode, orchestrator
        store = MagicMock()
        store.load_config.return_value = {}
        runner = MagicMock()
        runner.analyze_case.return_value = CaseAnalysis(case_nbr="01090001", mode="error", error="fetch failed")
        settings = {"mode": "robot", "paths": {"handsfree": "hf", "gather": "test-gather", "investigation": "inv"}}
        with patch.object(analysis_mode, "load", return_value=settings), \
            patch.object(analysis_mode, "store_for_mode", return_value=store), \
                patch.object(orchestrator, "HandsfreeRunner", return_value=runner), \
                patch.object(orchestrator, "_update_case_details"), patch.object(orchestrator, "_log_event"), \
                patch.object(orchestrator, "_track_processed") as track, \
                patch.object(orchestrator, "_auto_post_first_response") as post:
            orchestrator._analyze_and_enqueue(store, "01090001", owner_name="test")
        store.enqueue.assert_not_called()
        post.assert_not_called()
        self.assertEqual(track.call_args.kwargs["gather_root"], "test-gather")

    def test_robot_ledger_and_scan_cursor_are_independent_of_the_shared_store(self):
        from services.handsfree import analysis_mode
        from services.handsfree.queue import HandsfreeStore
        with tempfile.TemporaryDirectory() as temp:
            shared = HandsfreeStore(Path(temp) / "shared")
            shared.save_config({"auto_last_scan_at": "normal-time"})
            settings = {"mode": "robot", "paths": {"handsfree": str(shared.root)}}
            robot = analysis_mode.store_for_mode(shared, settings)
            self.assertEqual(robot.load_config()["auto_last_scan_at"], "")
            robot.mark_skipped("01090001", "test")
            robot.mark_customer_update("01090001", "robot-update")
            robot.save_config({"auto_last_scan_at": "robot-time"})
            self.assertTrue(robot.is_processed("01090001"))
            self.assertFalse(shared.is_processed("01090001"))
            self.assertEqual(shared.load_config()["auto_last_scan_at"], "normal-time")
            self.assertEqual(analysis_mode.store_for_mode(shared, settings).load_config()["auto_last_scan_at"],
                             "robot-time")
            self.assertIs(analysis_mode.store_for_mode(shared, {"mode": "handsfree"}), shared)

    def test_bad_mode_settings_do_not_leave_the_run_locked(self):
        from services.handsfree import analysis_mode, orchestrator
        with patch.object(orchestrator, "_store", return_value=MagicMock()), \
                patch.object(analysis_mode, "load", side_effect=ValueError("bad settings")):
            with self.assertRaises(ValueError):
                orchestrator.start_check_now("test")
        self.assertFalse(orchestrator._run_lock.locked())

    def test_robot_store_failure_does_not_change_shared_scan_state(self):
        from services.handsfree import analysis_mode, orchestrator
        shared = MagicMock()
        with patch.object(analysis_mode, "load", return_value={"mode": "robot", "paths": {}}), \
                patch.object(analysis_mode, "store_for_mode", side_effect=OSError("test directory unavailable")), \
                patch.object(orchestrator, "_set_state"), patch.object(orchestrator, "_log_event"):
            result = orchestrator.run_auto_scan(shared, owner="test")
        self.assertFalse(result["ok"])
        shared.save_config.assert_not_called()
        self.assertFalse(orchestrator._run_lock.locked())

    def test_robot_auto_scan_only_advances_its_own_cursor(self):
        from services.handsfree import analysis_mode, orchestrator
        from services.handsfree.queue import HandsfreeStore
        with tempfile.TemporaryDirectory() as temp:
            shared = HandsfreeStore(Path(temp) / "shared")
            shared.save_config({"auto_last_scan_at": "2026-01-01T00:00:00Z"})
            settings = {"mode": "robot", "paths": {"handsfree": str(shared.root)}}
            client = MagicMock()
            client.find_open_cases.return_value = []
            client.find_customer_updates.return_value = {}
            with patch.object(analysis_mode, "load", return_value=settings), \
                    patch.object(orchestrator, "IpsClient", return_value=client), \
                    patch.object(orchestrator, "_set_state"), patch.object(orchestrator, "_log_event"):
                result = orchestrator.run_auto_scan(shared, owner="test")
            self.assertTrue(result["ok"])
            self.assertTrue(client.find_customer_updates.call_args.kwargs["any_author"])
            self.assertEqual(shared.load_config()["auto_last_scan_at"], "2026-01-01T00:00:00Z")
            self.assertNotEqual(analysis_mode.store_for_mode(shared, settings).load_config()["auto_last_scan_at"], "")

    def test_only_robot_scan_queries_comments_from_all_authors(self):
        from services.handsfree.ips_client import build_customer_updates_soql
        normal = build_customer_updates_soql(["case-id"], "2026-01-01T00:00:00Z")
        robot = build_customer_updates_soql(["case-id"], "2026-01-01T00:00:00Z", any_author=True)
        self.assertIn("AND Core_IPS_Comment_Author_Type__c IN", normal)
        self.assertNotIn("AND Core_IPS_Comment_Author_Type__c IN", robot)

    def test_normal_auto_scan_keeps_the_existing_customer_query(self):
        from services.handsfree import analysis_mode, orchestrator
        from services.handsfree.queue import HandsfreeStore
        with tempfile.TemporaryDirectory() as temp:
            shared = HandsfreeStore(Path(temp) / "shared")
            client = MagicMock()
            client.find_open_cases.return_value = []
            client.find_customer_updates.return_value = {}
            with patch.object(analysis_mode, "load", return_value={"mode": "handsfree", "paths": {}}), \
                    patch.object(orchestrator, "IpsClient", return_value=client), \
                    patch.object(orchestrator, "_set_state"), patch.object(orchestrator, "_log_event"):
                result = orchestrator.run_auto_scan(shared, owner="test")
            self.assertTrue(result["ok"])
            self.assertEqual(client.find_customer_updates.call_args.kwargs, {})

    def test_local_switch_route_persists_and_refuses_remote_changes(self):
        from flask import Flask
        from blueprints.handsfree.handsfree_routes import handsfree_bp
        from services.handsfree import analysis_mode, scheduler
        app = Flask(__name__)
        app.register_blueprint(handsfree_bp)
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(analysis_mode, "settings_path", return_value=Path(temp) / "mode.json"), \
                patch.object(scheduler, "server_only_refusal", return_value=""):
            client = app.test_client()
            self.assertEqual(client.get("/handsfree/analysis_mode").json["mode"], "handsfree")
            self.assertEqual(client.post("/handsfree/analysis_mode", json={"mode": "robot"}).json["mode"], "robot")
            response = client.post("/handsfree/analysis_mode", json={"mode": "handsfree"},
                                   environ_base={"REMOTE_ADDR": "192.0.2.1"})
            self.assertEqual(response.status_code, 403)
            self.assertEqual(analysis_mode.load()["mode"], "robot")


class FakeAgent:
    def __init__(self):
        self.primed = {}
        self.messages = []
        self.current_log_path = ""
        self.capabilities = AgentCapabilityPolicy()

    def prime_with_context(self, **kwargs):
        self.primed = kwargs

    def chat(self, message, max_steps=6, **kwargs):
        self.messages.append((message, max_steps))
        return {"type": "report", "data": {"markdown_summary": "summary"}, "key_log_rows": []}


class TestDirectedAnalysis(unittest.TestCase):
    """The investigation reuses Handsfree's own agent; only what it is asked to look at differs."""

    def setUp(self):
        self.runner = HandsfreeRunner()
        self.agent = FakeAgent()
        self.agent.skills = {"connection_flow": object(), "wfd_p2p_flow": object()}
        self.built = []
        self.runner._build_agent = lambda domain="wifi", client=None: (self.built.append((domain, client)) or self.agent)

    def test_the_agent_is_built_primed_and_asked_with_the_investigators_objective(self):
        result = self.runner.analyze_log_directed(
            log_path="x.log", domain="bt", objective="Find the disconnect cause", case_nbr="01090001",
            subject="Drops", description="Wi-Fi drops", issue_type="Connectivity", attachment_time="10:00",
            env_detail={"OS version": "Windows 11"}, client="COUNTING_CLIENT")
        self.assertEqual(self.built, [("bt", "COUNTING_CLIENT")])
        self.assertEqual(self.agent.current_log_path, "x.log")
        self.assertEqual(self.agent.primed["case_nbr"], "01090001")
        self.assertEqual((self.agent.primed["subject"], self.agent.primed["issue_type"],
                          self.agent.primed["attachment_time"]), ("Drops", "Connectivity", "10:00"))
        self.assertTrue(self.agent.primed["description"].startswith("Wi-Fi drops"))
        self.assertEqual(self.agent.messages, [("Find the disconnect cause", 6)])      # Handsfree's own step limit
        self.assertEqual(result["type"], "report")

    def test_only_the_investigations_agent_is_given_the_raw_line_reader(self):
        self.assertFalse(self.agent.capabilities.raw_line_reader)
        self.runner.analyze_log_directed(log_path="x.log", domain="bt", objective="Find it")
        self.assertTrue(self.agent.capabilities.raw_line_reader)
        self.assertFalse(AgentCapabilityPolicy().raw_line_reader)             # the shared default is untouched

    def test_a_time_clue_is_added_to_the_message_like_the_analysis_does_for_an_issue_time(self):
        self.runner.analyze_log_directed(log_path="x.log", domain="bt", objective="Find it", issue_time="10:02")
        self.assertEqual(self.agent.messages[0][0], "Find it at around 10:02")

    def test_only_the_category_skill_subset_is_available_to_the_analyzer(self):
        selected = {"wfd_p2p_flow": self.agent.skills["wfd_p2p_flow"]}
        self.runner.analyze_log_directed(log_path="x.log", domain="wifi", objective="Inspect P2P",
                                         allowed_skills=selected)
        self.assertEqual(self.agent.skills, selected)
        with self.assertRaisesRegex(ValueError, "category Skills are unavailable"):
            self.runner.analyze_log_directed(log_path="x.log", domain="wifi", objective="Inspect P2P",
                                             allowed_skills={"unknown": object()})

    def test_a_broken_time_clue_never_stops_the_analysis(self):
        self.runner.analyze_log_directed(log_path="missing.log", domain="wifi", objective="Find it",
                                         issue_time="not a time at all")
        self.assertEqual(len(self.agent.messages), 1)

    def test_a_result_that_is_not_a_dict_becomes_an_error_result(self):
        self.agent.chat = lambda message, max_steps=6, **kw: "plain text"
        self.assertEqual(self.runner.analyze_log_directed(log_path="x.log", domain="bt", objective="o")["type"],
                         "error")

    def test_the_shared_agent_builder_still_defaults_to_the_shared_client(self):
        import inspect
        parameters = inspect.signature(HandsfreeRunner._build_agent).parameters
        self.assertIsNone(parameters["client"].default)
        self.assertEqual(parameters["domain"].default, "wifi")


class TestSnapshotAndStart(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runner = HandsfreeRunner()

    def analysis(self, **changes):
        analysis = CaseAnalysis(case_nbr="01090001")
        analysis.description = "Wi-Fi drops"
        analysis.clean_description = "Wi-Fi drops every few minutes"
        analysis.subject = "Drops"
        analysis.wifi_or_bt = "wifi"
        analysis.issue_times = ["12/01/2026 10:02"]
        analysis.log_path = str(self.root / "CAP_A" / "trace.etl.log")
        analysis.etl_path = str(self.root / "CAP_A" / "trace.etl")
        for key, value in changes.items():
            setattr(analysis, key, value)
        return analysis

    def test_the_snapshot_is_plain_data_with_a_path_for_every_capture(self):
        self.runner._inv = {"captures": {
            "wifi": [str(self.root / "CAP_A" / "trace.etl"), str(self.root / "CAP_B" / "trace.etl")],
            "ddd": [str(self.root / "CAP_C" / "ddd.etl")], "bt": [str(self.root / "BT_1" / "ibtpci-1.etl")]}}
        case_ctx = SimpleNamespace(attachment_list=[["new.zip", "u", ["12/01/2026 10:00", "d"]]])
        snapshot = self.runner._investigation_snapshot(self.analysis(), case_ctx)
        rows = {row["folder"]: row for row in snapshot["captures"]}
        self.assertEqual(sorted(rows), ["CAP_A", "CAP_B", "CAP_C"])               # the Wi-Fi domain: no BT captures
        self.assertTrue(rows["CAP_B"]["etl_path"].endswith("trace.etl"))
        self.assertEqual((rows["CAP_C"]["kind"], snapshot["domain"], snapshot["issue_times"]),
                         ("ddd", "wifi", ["12/01/2026 10:02"]))
        self.assertEqual(snapshot["clean_description"], "Wi-Fi drops every few minutes")
        self.assertEqual(snapshot["attachment_list"][0][0], "new.zip")
        bt = self.runner._investigation_snapshot(self.analysis(wifi_or_bt="bt"), case_ctx)
        self.assertEqual([row["folder"] for row in bt["captures"]], ["BT_1"])

    def test_a_snapshot_without_any_extracted_files_is_still_valid(self):
        self.runner._inv = {}
        snapshot = self.runner._investigation_snapshot(self.analysis(log_path="", etl_path=""),
                                                       SimpleNamespace(attachment_list=None))
        self.assertEqual((snapshot["captures"], snapshot["attachment_list"], snapshot["log_path"]), ([], [], ""))

    def test_nothing_starts_unless_the_switch_is_on(self):
        self.runner._inv = {"case_ctx": SimpleNamespace(comments=[], attachment_list=[])}
        with patch.dict(os.environ, {}, clear=False), \
                patch.object(investigation_parallel, "start_parallel") as start:
            os.environ.pop(investigation_parallel.PARALLEL_ENV, None)
            self.runner._start_investigation_parallel(self.analysis())
        start.assert_not_called()

    def test_with_the_switch_on_the_finished_analysis_is_handed_over_as_a_snapshot(self):
        ctx = SimpleNamespace(comments=[["2026-12-01 08:00", "Customer", "Wi-Fi drops"]], attachment_list=[])
        self.runner._inv = {"case_ctx": ctx, "trigger_update": "2026-12-01 08:00",
                            "captures": {"wifi": [str(self.root / "CAP_A" / "trace.etl")], "ddd": [], "bt": []}}
        with patch.dict(os.environ, {investigation_parallel.PARALLEL_ENV: "1"}), \
                patch.object(investigation_parallel, "start_parallel") as start:
            self.runner._start_investigation_parallel(self.analysis())
        kwargs = start.call_args.kwargs
        self.assertEqual(start.call_args.args[:3], ("01090001", ctx.comments, "Wi-Fi drops"))
        self.assertEqual(kwargs["trigger_update"], "2026-12-01 08:00")
        self.assertEqual(kwargs["log_snapshot"]["etl_path"], str(self.root / "CAP_A" / "trace.etl"))
        self.assertIsInstance(kwargs["log_runner"], HandsfreeRunner)
        self.assertIsNot(kwargs["log_runner"], self.runner)                       # never shares the run's own state

    def start_with(self, only):
        ctx = SimpleNamespace(comments=[["2026-12-01 08:00", "Customer", "Wi-Fi drops"]], attachment_list=[])
        self.runner._inv = {"case_ctx": ctx, "trigger_update": "", "captures": {"wifi": [], "ddd": [], "bt": []}}
        env = {investigation_parallel.PARALLEL_ENV: "1"}
        if only:
            env[investigation_parallel.ONLY_ENV] = "1"
        with patch.dict(os.environ, env), patch.object(investigation_parallel, "start_parallel") as start:
            os.environ.pop(investigation_parallel.ONLY_ENV, None) if not only else None
            self.runner._start_investigation_parallel(self.analysis(case_id="500ABC"))
        return start.call_args.kwargs.get("prepare_comments")

    def test_screenshots_are_read_by_the_investigation_only_when_handsfrees_own_analysis_was_skipped(self):
        self.assertIsNone(self.start_with(only=False))                         # Handsfree already described them
        prepare = self.start_with(only=True)
        rows = [["2026-12-01 08:00", "Customer", "Wi-Fi drops"]]
        added = rows + [["2026-12-01 08:00", "Customer", "[Images embedded in the comment of 2026-12-01 08:00 by "
                                                          "Customer] 1) a screenshot"]]
        with patch("services.handsfree.comment_images.annotate_case_comments",
                   return_value=(added, [{"descriptions": ["a screenshot"]}])) as annotate, \
                patch("services.handsfree.ips_client.IpsClient"):
            self.assertEqual(prepare(rows), added)
        self.assertEqual(annotate.call_args.args[2], "500ABC")                 # the Salesforce case id
        with patch("services.handsfree.comment_images.annotate_case_comments", side_effect=RuntimeError("down")), \
                patch("services.handsfree.ips_client.IpsClient"):
            self.assertEqual(prepare(rows), rows)                              # a failure leaves the comments as they were

    def test_it_never_raises_and_does_nothing_without_a_fetched_case(self):
        with patch.dict(os.environ, {investigation_parallel.PARALLEL_ENV: "1"}), \
                patch.object(investigation_parallel, "start_parallel", side_effect=RuntimeError("boom")) as start:
            self.runner._inv = {}
            self.runner._start_investigation_parallel(self.analysis())          # no case: nothing to hand over
            start.assert_not_called()
            self.runner._inv = {"case_ctx": SimpleNamespace(comments=[], attachment_list=[])}
            self.runner._start_investigation_parallel(self.analysis())          # a failing start is swallowed
            start.assert_called_once()

    def test_decoding_another_capture_reuses_an_existing_log_and_reports_a_failed_decode(self):
        etl = self.root / "CAP_B" / "trace.etl"
        etl.parent.mkdir()
        etl.write_text("etl", encoding="utf-8")
        capture = LogCapture("CAP_B", str(etl), kind="wifi")
        decoded = []
        self.runner._decode_etl = lambda path: decoded.append(path)
        self.assertEqual(self.runner._decode_capture(capture), "")                 # the decoder produced nothing
        self.assertEqual(decoded, [str(etl)])
        (self.root / "CAP_B" / "trace.etl.log").write_text("log", encoding="utf-8")
        self.assertEqual(self.runner._decode_capture(capture), str(etl) + ".log")  # already decoded: not run again
        self.assertEqual(len(decoded), 1)

    def test_a_bluetooth_capture_uses_the_bluetooth_decoder(self):
        capture = LogCapture("BT_1", str(self.root / "BT_1" / "ibtpci-1.etl"), kind="bt")
        self.runner._decode_bt = lambda path: "decoded.hci.txt"
        with patch("services.etl_parser.bt_parser.find_ready_hci", return_value=""):
            self.assertEqual(self.runner._decode_capture(capture), "decoded.hci.txt")


class TestRunnerKeepsItsOwnBehavior(unittest.TestCase):
    def test_analyze_case_keeps_image_setting_and_investigation_since(self):
        runner = HandsfreeRunner()
        analysis = CaseAnalysis(case_nbr="01090001")
        with patch.object(runner, "_analyze_case", return_value=analysis) as analyze, \
                patch.object(runner, "_join_echo_advice"), patch.object(runner, "_snap_analysis"), \
                patch.object(runner, "_start_investigation_parallel") as start:
            result = runner.analyze_case("01090001", trigger_update="2026-12-14T09:00:00",
                                         since="2026-12-01T00:00:00", reader_sees_images=True)

        self.assertIs(result, analysis)
        self.assertTrue(analyze.call_args.kwargs["reader_sees_images"])
        self.assertEqual(runner._inv["since"], "2026-12-01T00:00:00")
        start.assert_called_once_with(analysis)

    def test_orchestrator_passes_image_setting_and_since_together(self):
        from services.handsfree import orchestrator
        store = MagicMock()
        store.load_config.return_value = {"reader_sees_images": True}
        analysis = CaseAnalysis(case_nbr="01090001", mode="unsupported")
        runner = MagicMock()
        runner.analyze_case.return_value = analysis
        with patch.object(orchestrator, "HandsfreeRunner", return_value=runner), \
                patch.object(orchestrator, "_update_case_details"), patch.object(orchestrator, "_log_event"), \
                patch.object(orchestrator, "_track_processed"):
            orchestrator._analyze_and_enqueue(store, "01090001", owner_name="test",
                                               trigger_update="2026-12-14T09:00:00",
                                               since="2026-12-01T00:00:00")

        self.assertEqual(runner.analyze_case.call_args.kwargs["since"], "2026-12-01T00:00:00")
        self.assertTrue(runner.analyze_case.call_args.kwargs["reader_sees_images"])
        self.assertEqual(runner.analyze_case.call_args.kwargs["trigger_update"], "2026-12-14T09:00:00")

    def test_analyze_case_starts_the_investigation_only_after_the_analysis_and_resets_per_run(self):
        runner = HandsfreeRunner()
        order = []
        analysis = CaseAnalysis(case_nbr="01090001")
        runner._analyze_case = lambda *a, **k: (order.append("analysis") or analysis)
        runner._join_echo_advice = lambda a: order.append("echo")
        runner._snap_analysis = lambda *a, **k: order.append("snap")
        runner._start_investigation_parallel = lambda a: order.append("investigation")
        runner._inv = {"stale": "value from an earlier run"}
        self.assertIs(runner.analyze_case("01090001", trigger_update="ts"), analysis)
        self.assertEqual(order, ["analysis", "echo", "snap", "investigation"])
        self.assertNotIn("stale", runner._inv)
        self.assertEqual(runner._inv["trigger_update"], "ts")


if __name__ == "__main__":
    unittest.main()
