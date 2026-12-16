"""An IPS case titled "software feature check / review" gets a settings check
instead of a debug (services/handsfree/feature_check.py).

The check tool is a separate private project, so a small stand-in with the
same two functions is written to a temp folder here. The queue is a real
HandsfreeStore in a temp folder; download, extraction and decoding are
stand-ins; nothing reaches IPS, the AI or the shared folder.
"""
import os
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from configs import global_configs
from services import gather_service as gather
from services.handsfree import feature_check as fc
from services.handsfree import orchestrator as orch
from services.handsfree import queue as hf_queue
from services.handsfree.composer import AI_MARKER, ECHO_SECTION_START
from services.handsfree.runner import HandsfreeRunner

CASE = "01090009"
TITLE = "[ACME][BE211] Software Feature Check"
FAKE_TOOL = '''
INTERFACE = 1
from pathlib import Path
def has_driver_load(p):
    return b"LOAD" in Path(p).read_bytes()
def check_log(p):
    status = Path(p).read_text().strip()
    if status == "crash":
        raise ValueError("bad log")
    return {"status": status, "customer_text": "Result: 1 setting to fix.",
            "internal_text": "Rule learned from: OTHER-CUSTOMER-CASE"}
'''


class _Ai:
    def __getattr__(self, name):
        raise AssertionError("a feature check must not use the AI: " + name)


class TestTitle(unittest.TestCase):
    def test_titles_that_ask_for_a_check(self):
        for t in ("Software feature check", "[ACME][X1] SW Feature Review", "software_feature_check_X1",
                  "Software-Feature-Check for BE211", "[Software][Feature check] X1", "Software features  review",
                  "Ｓｏｆｔｗａｒｅ feature check"):
            self.assertTrue(fc.is_feature_check(t), t)

    def test_other_titles(self):
        for t in ("", None, "[ASUS][BE211] Layout review", "Request for schematic review", "Feature check",
                  "Wi-Fi drops after software update", "Software feature checklist is missing",
                  "Please help to check the log of the FeatureExt driver"):
            self.assertFalse(fc.is_feature_check(t), t)


class _Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hf_feature_check_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.tool = self.tmp / "tool"
        (self.tool / "oem_precheck").mkdir(parents=True)
        (self.tool / "oem_precheck" / "__init__.py").write_text("")
        (self.tool / "oem_precheck" / "case_check.py").write_text(FAKE_TOOL)
        self.addCleanup(self._forget_tool)
        self._forget_tool()
        self.archives = {}          # name -> [(folder, raw bytes, decoded text)] | Exception
        self.decoded = []
        self.downloads = []
        self.store = hf_queue.HandsfreeStore(self.tmp / "handsfree")
        dload = types.ModuleType("utils.attachment_download")
        dload.run_dload_threads = self._dload
        unzip = types.ModuleType("utils.attachment_decompose")
        unzip.process_single_zip = self._unzip
        for p in (patch.dict(os.environ, {fc.TOOL_DIR_ENV: str(self.tool)}),
                  patch.object(hf_queue, "open_store", return_value=self.store),
                  patch.object(orch, "_store", return_value=self.store),
                  patch.dict(sys.modules, {"utils.attachment_download": dload,
                                           "utils.attachment_decompose": unzip}),
                  patch.object(gather, "_collection_enabled", return_value=False),
                  patch.object(global_configs.app_config, "llm_helper", _Ai(), create=True),
                  patch.object(HandsfreeRunner, "_decode_etl", self._decode)):
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def _forget_tool():
        for n in [n for n in sys.modules if n.split(".")[0] == "oem_precheck"]:
            del sys.modules[n]

    def _dload(self, items, folder, socketio=None):
        name = items[0][0]
        self.downloads.append(name)
        return [] if self.archives[name] == "no download" else [[name, name, False]]

    def _unzip(self, path, folder, already):
        content = self.archives[path]
        if isinstance(content, Exception):
            raise content
        etls = []
        for sub, raw, text in content:
            d = self.tmp / "case" / Path(path).stem / sub
            d.mkdir(parents=True, exist_ok=True)
            etl = d / "WifiDriverIHVSession.etl.001"
            etl.write_bytes(raw)
            (d / "answer").write_text(text)
            etls.append(str(etl))
        return etls, [], [], [], []

    def _decode(self, etl):
        self.decoded.append(Path(etl).parent.name)
        text = (Path(etl).parent / "answer").read_text()
        if text == "no pdb":
            raise RuntimeError("the PDB could not be extracted")
        Path(etl + ".log").write_text(text)

    def _run(self, subject=TITLE, trigger="", stamps=None, subcategory="LAN"):
        names = list(self.archives)
        stamps = stamps or [f"2026-12-0{i + 1} 06:00:00" for i in range(len(names))]
        ctx = types.SimpleNamespace(
            source="ips", id="500X", subject=subject, description="please check", subcategory=subcategory,
            env_detail={}, comments=[], case_download_dir=str(self.tmp / "case"),
            attachment_list=[[n, "url", [s]] for n, s in zip(names, stamps)])
        return orch._analyze_and_enqueue(self.store, CASE, case_id="500X", subject=subject, owner_name="Owner",
                                         case_ctx=ctx, trigger_update=trigger)

    def _status(self, rec):
        return rec["analysis"]["feature_check"]["status"]


class TestRun(_Case):
    def test_one_draft_with_the_result_whatever_the_subcategory(self):
        self.archives = {"a.zip": [("PC_01-12-2026_10-00-00_1", b"..LOAD..", "checked")]}
        rec = self._run()
        self.assertEqual((rec["mode"], self._status(rec)), ("feature_check", "checked"))
        customer, _, internal = rec["draft_plain"].partition(ECHO_SECTION_START)
        self.assertIn("Result: 1 setting to fix.", customer)
        self.assertNotIn("OTHER-CUSTOMER-CASE", customer)
        self.assertIn("OTHER-CUSTOMER-CASE", internal)
        self.assertEqual(len(self.store.list_drafts(include_closed=True)), 1)      # no first-response draft
        self.assertTrue(rec["shared_log_path"])

    def test_auto_post_option_never_posts_it(self):
        self.store.save_config({"auto_post_first_response": True, "rest_field_map": {"x": "y"}})
        for content in ([("PC_01-12-2026_10-00-00_1", b"LOAD", "checked")], []):
            self.archives = {"a.zip": content}
            with patch.object(orch, "approve_and_post") as post:
                self._run()
            post.assert_not_called()

    def test_only_captures_with_a_driver_load_are_decoded_newest_first(self):
        self.archives = {"a.zip": [("PC_01-12-2026_10-00-00_1", b"LOAD", "checked"),
                                   ("PC_03-12-2026_10-00-00_1", b"....", "no_driver_load"),
                                   ("PC_02-12-2026_10-00-00_1", b"LOAD", "checked")]}
        self._run()
        self.assertEqual(self.decoded, ["PC_02-12-2026_10-00-00_1"])

    def test_a_partial_result_is_replaced_by_a_full_one(self):
        self.archives = {"a.zip": [("PC_02-12-2026_10-00-00_1", b"LOAD", "partial"),
                                   ("PC_01-12-2026_10-00-00_1", b"LOAD", "checked")]}
        rec = self._run()
        self.assertEqual(self._status(rec), "checked")
        self.assertIn("PC_01-12-2026", rec["analysis"]["feature_check"]["capture"])

    def test_no_driver_load_is_confirmed_by_decoding_then_asks_for_a_log(self):
        self.archives = {"a.zip": [("PC_01-12-2026_10-00-00_1", b"....", "no_driver_load")]}
        rec = self._run()
        self.assertEqual((self._status(rec), len(self.decoded)), ("no_driver_load", 1))
        self.assertIn("disable the Intel Wi-Fi adapter and enable it again", rec["draft_plain"])

    def test_newest_archive_without_a_log_falls_back_to_the_one_before(self):
        self.archives = {"log.zip": [("PC_01-12-2026_10-00-00_1", b"LOAD", "checked")], "photos.zip": []}
        rec = self._run()
        self.assertEqual(self.downloads, ["photos.zip", "log.zip"])
        self.assertEqual((self._status(rec), rec["analysis"]["chosen_attachment"]), ("checked", "log.zip"))
        self.assertIn("photos.zip: no Wi-Fi driver trace inside", rec["draft_plain"])

    def test_no_usable_archive(self):
        for archives, want in (({}, "no_archive"), ({"a.zip": []}, "no_wifi_log"),
                               ({"a.zip": "no download"}, "unreadable"), ({"a.zip": OSError("bad zip")}, "unreadable")):
            self.archives = archives
            rec = self._run()
            self.assertEqual(self._status(rec), want)
            self.assertIn("Could you please upload a new log", rec["draft_plain"])

    def test_our_own_failure_is_not_put_on_the_customer(self):
        for content in ("no pdb", "crash"):
            self.archives = {"a.zip": [("PC_01-12-2026_10-00-00_" + content, b"LOAD", content)]}
            rec = self._run()
            self.assertEqual(self._status(rec), "failed")
            self.assertNotIn("Hello,", rec["draft_plain"])
            self.assertIn("Nothing was drafted for the customer", rec["draft_plain"])

    def test_new_comment_without_a_new_log_is_a_note(self):
        self.archives = {"a.zip": [("PC_01-12-2026_10-00-00_1", b"LOAD", "checked")]}
        self._run()
        self.assertEqual(self._status(self._run(trigger="2026-12-16T08:00:00.000+0000")), "no_new_log")
        self.assertEqual(self._status(self._run()), "checked")          # a manual run checks again
        rec = self._run(trigger="2026-12-16T08:00:00.000+0000", stamps=["2099-01-01 00:00:00"])
        self.assertEqual(self._status(rec), "checked")                  # a new upload too

    def test_without_the_tool_the_case_takes_the_normal_route(self):
        shutil.rmtree(self.tool)
        self.assertIsNone(self._run())      # subcategory LAN: skipped as unsupported, as before
        self.assertEqual(self.downloads, [])

    def test_a_tool_with_another_interface_is_refused(self):
        (self.tool / "oem_precheck" / "case_check.py").write_text("INTERFACE = 2\n")
        self.archives = {"a.zip": []}
        rec = self._run()
        self.assertEqual(self._status(rec), "failed")
        self.assertIn("interface 2", rec["draft_plain"])


class TestApprove(_Case):
    def _approve(self, rec, visibility):
        posted = []

        class _Ips:
            FIELD_RICH_BODY = "b"

            def post_comment(self, case_id, html, **kw):
                posted.append(kw["plain_body"])
                return types.SimpleNamespace(ok=True, detail={}, comment_id="C1", backend="rest", error="",
                                             to_dict=lambda: {"ok": True})
        with patch.object(orch, "IpsClient", _Ips), \
                patch("services.handsfree.local_settings.effective_config", return_value={"post_backend": "rest"}):
            out = orch._approve_and_post_locked(rec["draft_id"], None, {"name": "R"}, visibility)
        return out, posted

    def test_customer_post_has_no_reviewer_section(self):
        self.archives = {"a.zip": [("PC_01-12-2026_10-00-00_1", b"LOAD", "checked")]}
        _, posted = self._approve(self._run(), "external")
        self.assertEqual(len(posted), 1)
        self.assertIn("Result: 1 setting to fix.", posted[0])
        self.assertNotIn("OTHER-CUSTOMER-CASE", posted[0])
        self.assertNotIn(ECHO_SECTION_START, posted[0])

    def test_reviewer_note_cannot_go_to_the_customer(self):
        self.archives = {"a.zip": [("PC_01-12-2026_10-00-00_1", b"LOAD", "crash")]}
        rec = self._run()
        out, posted = self._approve(rec, "external")
        self.assertFalse(out["ok"])
        self.assertIn("reviewer only", out["error"])
        self.assertEqual(posted, [])
        self.assertIn(AI_MARKER, self.store.get(rec["draft_id"])["draft_plain"])
        self.assertIn("Nothing was drafted", self.store.get(rec["draft_id"])["draft_plain"])


if __name__ == "__main__":
    unittest.main()
