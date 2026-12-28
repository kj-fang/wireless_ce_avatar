"""The narrowing switch through the whole investigation: which gate stops the case where, what it costs
(nothing is analyzed), and what the customer is asked. No real model, archive or log agent is used."""
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from services.handsfree.investigation_demo import run_manual_question
from services.handsfree.investigation_logsource import AnalysisContext, LogCapture, LogSource
from services.handsfree.investigation_narrowing import ANALYSIS_INPUT_TOKEN_CAP
from unit_tests.test_handsfree_investigation_demo import fake_llm
from unit_tests.test_handsfree_investigation_narrowing import ASSERT, log_lines
from unit_tests.test_handsfree_investigation_reallog import TempFiles

NO_TIME = "Please help to check why the Wi-Fi didn't work. The log is uploaded in below"   # case 01038996
WITH_TIME = "Wi-Fi stopped working at 17:05 on 11/25/2026, the log is uploaded in below"
CENTER = datetime(2026, 11, 25, 17, 5, 0)


def llm():
    return fake_llm(json.dumps({"route": "DEBUG_REQUIRED", "reason": "Failure"}))


def log_plan(hints=("NIC_EVENT_SW_ERROR",), **fields):
    return json.dumps({"status": "NEED_EVIDENCE", "source_kind": "LOG", "reason": "Look at the failure",
                       "requested_fact": "The earliest failure",
                       "log_categories": ["connectivity"] if hints else [],
                       "next_step": "Analyze the log", **fields})


STOP = json.dumps({"status": "INCONCLUSIVE", "reason": "Nothing more to check", "next_step": "Ask"})


class NarrowingFlow(TempFiles):
    def build(self, *, lines=None, covers=True, archives=("NEW.zip",), loader=None):
        self.analyses = []
        self.excerpts = []
        self.loads = []
        self.original = None
        path = self.write_log("a.etl.log", lines if lines is not None else log_lines(600))
        self.original = path

        def analyze(**kwargs):
            self.analyses.append(kwargs)
            kwargs["client"].chat.completions.create(model="m", messages=[{"role": "user", "content": "Analyze"}])
            seen = Path(kwargs["log_path"]).read_text(encoding="utf-8").splitlines()
            self.excerpts.append(seen)
            return {"type": "report", "data": {"markdown_summary": "analysis"},
                    "key_log_rows": [{"lineNumber": len(seen), "text": seen[-1]}]}   # a cited line that is really there

        def default_loader(name, issue_time=""):
            self.loads.append((name, issue_time))
            return {"error": "not used in this test"}

        self.aligned = []

        def align(raw, log_path):
            self.aligned.append(raw)
            return {"log": CENTER, "inside": covers, "customer": CENTER, "anchor": "test"}

        rows = [{"name": name, "uploaded": "2026-12-08 09:37:21", "delta_s": -67, "tier": 0} for name in archives]
        source = LogSource(domain="wifi", captures=[LogCapture("CAP_A", str(self.root / "a.etl"), log_path=path)],
                           current_id="CAP_A", attachments=rows, decode=None, analyze=analyze,
                           context=AnalysisContext(case_nbr="01038996", issue_time="11/16/2026 10:00"),
                           formal_archive="NEW.zip", archive_loader=loader or default_loader, align=align)
        source.skills = {"connection_flow": SimpleNamespace(
            name="Connection Flow", description="test", keywords=["NIC_EVENT_SW_ERROR"],
            exclusive=[], expert_rules="test rules")}
        return source

    def execute(self, source, plans, comment=WITH_TIME, narrowing=True):
        events, replies = [], iter(plans)
        result = run_manual_question(comment, self.root / "store", llm=llm(), log_source=source,
                                     ask_investigation=lambda prompt: next(replies), progress=events.append,
                                     narrowing=narrowing, case_context=True)
        return result, events


class TestSwitchLine(NarrowingFlow):
    def test_the_run_records_which_switches_were_on(self):
        _, events = self.execute(self.build(), [log_plan(), STOP])
        line = next(e for e in events if e.get("step") == "SWITCHES")
        self.assertIn("Log narrowing: ON", line["message"])
        self.assertIn("limit 30,000 tokens", line["message"])
        self.assertTrue(line["narrowing"])
        self.assertEqual(line["model_usage"], "NO_MODEL_CALL")

    def test_it_says_off_when_off(self):
        _, events = self.execute(self.build(), [log_plan(), STOP], narrowing=False)
        self.assertIn("Log narrowing: OFF", next(e for e in events if e.get("step") == "SWITCHES")["message"])

    def test_a_caller_that_does_not_ask_gets_no_switch_event_and_no_change(self):
        events, plans = [], iter([log_plan(), STOP])
        run_manual_question(WITH_TIME, self.root / "store", llm=llm(), log_source=self.build(),
                            ask_investigation=lambda prompt: next(plans), progress=events.append)
        self.assertFalse(any(e.get("step") == "SWITCHES" for e in events))


class TestComment01038996WithoutATime(NarrowingFlow):
    def test_no_time_in_the_triggering_comment_stops_before_any_archive_or_analysis(self):
        result, events = self.execute(self.build(), [log_plan()], comment=NO_TIME)
        state = result["state"]
        self.assertEqual(state["status"], "INCONCLUSIVE")
        self.assertEqual(self.analyses, [])                    # nothing analyzed
        self.assertEqual(self.loads, [])                       # nothing downloaded
        self.assertEqual([item["status"] for item in state["evidence_requests"]], ["NOT_FOUND"])
        stop = next(e for e in events if e.get("stopped_before_analysis"))
        self.assertTrue(stop["asks_customer"])
        self.assertIn("states no time", stop["message"])
        self.assertIn("exact date and time", result["reviewer_draft"])        # the fixed request wording

    def test_a_time_in_an_earlier_comment_does_not_count(self):
        # The history holds a time; the triggering comment does not.
        events, replies = [], iter([log_plan()])
        result = run_manual_question(NO_TIME, self.root / "store", llm=llm(), log_source=self.build(),
                                     history=["Customer: it failed at 17:03 yesterday"], narrowing=True,
                                     ask_investigation=lambda prompt: next(replies), progress=events.append)
        self.assertEqual(result["state"]["status"], "INCONCLUSIVE")
        self.assertEqual(self.analyses, [])


class TestTheLogIsNarrowed(NarrowingFlow):
    def test_a_small_window_is_analyzed_once_with_the_time_and_the_token_allowance(self):
        source = self.build()
        result, events = self.execute(source, [log_plan(), STOP])
        self.assertEqual(len(self.analyses), 1)
        self.assertEqual(self.analyses[0]["issue_time"], "11/25/2026-17:05:00")      # the log-clock time, not Echo's
        done = next(e for e in events if e.get("window_lines"))
        self.assertIn("±5 min", done["message"])
        self.assertIn("triggering comment", done["window_center"])
        self.assertEqual(result["state"]["status"], "INCONCLUSIVE")
        self.assertEqual(self.analyses[0]["domain"], "wifi")

    def test_a_later_comment_on_the_same_log_analyzes_it_again_instead_of_failing(self):
        # Seen on case 01038996: the third request asked about the log the first one had already read, and the
        # round count restarts on a resumed run, so both runs named the file "capture (analysis 1)".
        self.execute(self.build(), [log_plan(), STOP])
        plans = iter([log_plan(requested_fact="What follows it"), STOP])
        second = run_manual_question(WITH_TIME + " (second question)", self.root / "store", llm=llm(),
                                     log_source=self.build(), resume=True, narrowing=True, case_context=True,
                                     ask_investigation=lambda prompt: next(plans), progress=lambda e: None)
        self.assertEqual(len(self.analyses), 1)                     # build() restarted the list: this run's analysis
        self.assertNotEqual(second["state"]["status"], "BLOCKED")
        references = [item["source_reference"] for item in second["state"]["evidence_items"]
                      if item["source_type"] == "LOG_FILE"]
        self.assertEqual(len(references), 2)
        self.assertEqual(len(set(references)), 2)

    def test_the_analyzer_reads_a_small_filtered_copy_and_its_citation_points_at_the_original_line(self):
        result, events = self.execute(self.build(), [log_plan(), STOP])
        original = Path(self.original).read_text(encoding="utf-8").splitlines()
        self.assertNotEqual(self.analyses[0]["log_path"], self.original)
        self.assertLess(len(self.excerpts[0]), len(original))
        self.assertTrue(all(line in original for line in self.excerpts[0]))        # copied, never rewritten
        self.assertFalse(Path(self.analyses[0]["log_path"]).exists())               # temporary copy removed
        cited = result["state"]["log_findings"][0]["observations"][0]
        number = cited["source_location"]["line_start"]
        self.assertEqual(cited["text"], original[number - 1])                       # an ORIGINAL line number
        self.assertGreater(number, 1)

    def test_the_customers_time_places_the_window_even_when_echo_names_another(self):
        from services.handsfree.investigation_narrowing import find_trigger_time
        self.execute(self.build(), [log_plan(log_time_hint="11/25/2026-17:05:00.000"), STOP])
        self.assertEqual(self.aligned[-1], find_trigger_time(WITH_TIME))            # Echo's time was not needed
        self.assertNotIn("11/25/2026-17:05:00.000", self.aligned)
        self.assertEqual(self.analyses[0]["issue_time"], "11/25/2026-17:05:00")

    def test_the_archive_is_chosen_by_evidence_and_audited_as_such(self):
        result, events = self.execute(self.build(), [log_plan(), STOP])
        decisions = [item for item in result["state"]["agent_decisions"] if item["decision"] == "LOG_ARCHIVE_CHOSEN"]
        self.assertEqual([item["agent"] for item in decisions], ["EVIDENCE_RETRIEVAL"])
        self.assertTrue(any(e.get("step") == "ARCHIVE_CHOICE" and e["role"] == "EVIDENCE_RETRIEVAL" for e in events))
        self.assertFalse(any(e.get("step") == "ARCHIVE_CHOICE" and e["role"] == "ORCHESTRATOR" for e in events))

    def test_a_window_over_the_limit_stops_at_evidence_and_nothing_is_analyzed(self):
        source = self.build(lines=log_lines(2000, per_second=8, hit_every=1))
        result, events = self.execute(source, [log_plan()])
        self.assertEqual(self.analyses, [])
        self.assertEqual(result["state"]["status"], "BLOCKED")                       # internal, not the customer's
        self.assertEqual(result["state"]["evidence_requests"][0]["status"], "PARTIAL")
        stop = next(e for e in events if e.get("stopped_before_analysis"))
        self.assertFalse(stop["asks_customer"])
        self.assertIn("-token limit", stop["message"])
        self.assertIn("NIC_EVENT_SW_ERROR", stop["message"])                       # the keyword counts are shown
        self.assertEqual(stop["search_status"], "PARTIAL")
        self.assertNotIn("exact date and time", result["reviewer_draft"])

    def test_a_request_without_keywords_stops_before_any_archive_is_prepared(self):
        result, _ = self.execute(self.build(), [log_plan(hints=[])])
        self.assertEqual(self.analyses, [])
        self.assertEqual(self.loads, [])
        self.assertEqual(result["state"]["status"], "BLOCKED")

    def test_no_archive_covering_the_time_asks_the_customer(self):
        source = self.build(covers=False, archives=("A.zip", "B.zip"))
        result, events = self.execute(source, [log_plan()])
        self.assertEqual(self.analyses, [])
        self.assertEqual(result["state"]["status"], "INCONCLUSIVE")
        stop = next(e for e in events if e.get("stopped_before_analysis"))
        self.assertTrue(stop["asks_customer"])
        self.assertIn("No archive of this case holds a log covering", stop["message"])
        self.assertIn("exact date and time", result["reviewer_draft"])


class TestSwitchedOffNothingChanges(NarrowingFlow):
    def test_with_narrowing_off_a_comment_without_a_time_still_uses_skill_keywords(self):
        result, events = self.execute(self.build(), [log_plan(log_time_hint="11/25/2026-17:05:00.000"), STOP],
                                  comment=NO_TIME, narrowing=False)
        self.assertEqual(len(self.analyses), 1)
        self.assertEqual(self.analyses[0]["issue_time"], "11/25/2026-17:05:00.000")   # Echo's hint, untouched
        self.assertTrue(any(e.get("step") == "ARCHIVE_CHOICE" and e["role"] == "ORCHESTRATOR" for e in events))
        self.assertFalse(any(e.get("stopped_before_analysis") for e in events))


class TestAnalysisInputAllowance(NarrowingFlow):
    def test_the_analysis_stops_calling_the_model_once_its_input_allowance_is_spent(self):
        calls = []

        def analyze(**kwargs):
            for _ in range(5):
                kwargs["client"].chat.completions.create(model="m", messages=[{"role": "user", "content": "Analyze"}])
                calls.append(1)
            return {"type": "report", "data": {"markdown_summary": "never reached"}, "key_log_rows": []}

        source = self.build()
        source._analyze = analyze
        model = llm()
        inner = model.client.chat.completions.create

        def create(**kwargs):
            if kwargs["messages"][-1]["content"] == "Analyze":
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="x"))],
                                       usage=SimpleNamespace(prompt_tokens=ANALYSIS_INPUT_TOKEN_CAP // 2 + 1,
                                                             completion_tokens=5, total_tokens=0))
            return inner(**kwargs)

        model.client.chat.completions.create = create
        events, plans = [], iter([log_plan(), STOP])
        result = run_manual_question(WITH_TIME, self.root / "store", llm=model, log_source=source, narrowing=True,
                                     ask_investigation=lambda prompt: next(plans), progress=events.append)
        self.assertEqual(len(calls), 2)                        # two calls spent the allowance; the third was refused
        failed = next(e for e in events if e["role"] == "LOG_ANALYZER" and e["phase"] == "failed")
        self.assertIn("input allowance", failed["message"])
        self.assertEqual(result["state"]["log_findings"], [])


class TestACitedBlankLine(NarrowingFlow):
    def test_a_blank_line_the_agent_cites_is_dropped_not_fatal(self):
        # Context lines around a match can be blank; citing one used to raise and lose the whole analysis.
        lines = log_lines(600)
        hits = [number for number, line in enumerate(lines) if "NIC_EVENT_SW_ERROR" in line]
        lines[hits[3] + 1] = ""                       # the line right after a match is blank, so it is kept as context
        source = self.build(lines=lines)

        def analyze(**kwargs):
            kwargs["client"].chat.completions.create(model="m", messages=[{"role": "user", "content": "Analyze"}])
            seen = Path(kwargs["log_path"]).read_text(encoding="utf-8").splitlines()
            blank = seen.index("") + 1
            return {"type": "report", "data": {"markdown_summary": "analysis"},
                    "key_log_rows": [{"lineNumber": blank, "text": ""}, {"lineNumber": 1, "text": seen[0]}]}

        source._analyze = analyze
        result, _ = self.execute(source, [log_plan(), STOP])
        finding = result["state"]["log_findings"][0]
        self.assertEqual(len(finding["observations"]), 1)                       # only the real line survives
        self.assertTrue(any("did not match the decoded file" in item for item in finding["unknowns"]))


class TestReplyAfterAnAnalysis(NarrowingFlow):
    def test_an_inconclusive_case_with_log_findings_is_not_answered_with_the_fixed_request(self):
        result, events = self.execute(self.build(), [log_plan(), STOP])
        state = result["state"]
        self.assertEqual(state["status"], "INCONCLUSIVE")
        self.assertTrue(state["log_findings"])
        self.assertNotIn("exact date and time", result["reviewer_draft"])        # not asked for what was given
        self.assertTrue(any(call["role"] == "REPLY_WRITER" for call in state["usage_calls"]))
        self.assertTrue(any("explanation of what the log showed" in e["message"] for e in events))


class TestAgentStepsAreShown(NarrowingFlow):
    def test_the_steps_the_log_agent_takes_are_reported_with_the_analysis(self):
        source = self.build()
        original = source._analyze

        def analyze(**kwargs):
            callback = kwargs["step_callback"]
            callback({"role": "agent", "content": "💭 **Reasoning Step 1/6** — Thinking..."})
            callback({"role": "agent", "content": "🔍 **Fetching filtered logs** for `Connectivity`...\nmore"})
            callback({"role": "agent", "content": "✅ **Conclusion reached!** Generating report."})
            return original(**kwargs)

        source._analyze = analyze
        _, events = self.execute(source, [log_plan(), STOP])
        done = next(e for e in events if e["role"] == "LOG_ANALYZER" and e["phase"] == "completed")
        self.assertEqual(done["agent_steps"], ["🔍 **Fetching filtered logs** for `Connectivity`...",
                                               "✅ **Conclusion reached!** Generating report."])
