"""The investigation-only switch: off, Handsfree's analysis is untouched; on, it stops right after the case was
fetched and only the multi-agent investigation runs."""
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from services.handsfree import investigation_parallel
from services.handsfree.investigation_parallel import ONLY_ENV, PARALLEL_ENV, investigation_only_enabled
from services.handsfree.runner import HandsfreeRunner


def case_context(subcategory="Wi-Fi"):
    return SimpleNamespace(
        id="500abc", subject="Wi-Fi issue", description="Wi-Fi stopped working", subcategory=subcategory,
        env_detail={}, comments=[["2026-12-08 09:38:28", "Customer", "Please check"]], attachment_list=[],
        case_download_dir="", source="ips", wifi_or_bt="wifi", messages=[], image_files=[])


class TestSwitch(unittest.TestCase):
    def test_it_is_off_unless_asked_for(self):
        self.assertFalse(investigation_only_enabled({}))
        self.assertFalse(investigation_only_enabled({ONLY_ENV: "0"}))
        for value in ("1", "true", "YES", " on "):
            self.assertTrue(investigation_only_enabled({ONLY_ENV: value}), value)


class TestAnalyzeCase(unittest.TestCase):
    def run_case(self, environ, subcategory="Wi-Fi"):
        events, started = [], []
        runner = HandsfreeRunner(progress_cb=lambda stage, detail: events.append((stage, detail)))
        runner._start_investigation_parallel = lambda analysis: started.append(analysis.case_nbr)
        with mock.patch.dict(os.environ, environ, clear=False):
            for name in (ONLY_ENV, PARALLEL_ENV):
                if name not in environ:
                    os.environ.pop(name, None)
            try:
                analysis = runner.analyze_case("01038996", case_ctx=case_context(subcategory))
            except Exception as error:               # the normal analysis needs a real model and log
                analysis = error
        return analysis, events, started

    def test_on_with_the_investigation_on_skips_the_analysis_and_hands_the_case_over(self):
        analysis, events, started = self.run_case({ONLY_ENV: "1", PARALLEL_ENV: "1"})
        self.assertEqual(analysis.mode, "investigation_only")
        self.assertIn("Investigation-only mode", analysis.error)
        self.assertEqual(started, ["01038996"])                            # the investigation is still started
        stages = [stage for stage, _ in events]
        self.assertIn("investigation_only", stages)
        for later in ("request_classification", "triage", "case_reader", "log_agent"):
            self.assertNotIn(later, stages)                                 # none of Handsfree's own steps ran

    def test_on_without_the_investigation_does_not_skip_anything(self):
        analysis, events, _ = self.run_case({ONLY_ENV: "1"})
        self.assertTrue(any("nothing to run" in detail for stage, detail in events if stage == "investigation_only"))
        self.assertNotEqual(getattr(analysis, "mode", None), "investigation_only")

    def test_off_the_analysis_goes_on_as_before(self):
        analysis, events, _ = self.run_case({PARALLEL_ENV: "1"})
        self.assertNotIn("investigation_only", [stage for stage, _ in events])
        self.assertNotEqual(getattr(analysis, "mode", None), "investigation_only")

    def test_a_case_that_is_not_wifi_or_bt_is_still_turned_away_first(self):
        analysis, _, _ = self.run_case({ONLY_ENV: "1", PARALLEL_ENV: "1"}, subcategory="Display")
        self.assertEqual(analysis.mode, "unsupported")


if __name__ == "__main__":
    unittest.main()
