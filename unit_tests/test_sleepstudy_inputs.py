"""Inputs the Sleep Study analysis has to read, as real bug attachments hold them.

Found by running the analysis over the reports and driver logs attached to 65
WIFI Jira bugs (Modern Standby / SW DRIPS, 2016-2026):

  - reports from Windows builds up to about 2023 write some values in hex
    ("Value":0x0), which is JavaScript but not JSON: the report did not load;
  - reports from Windows 10 up to about 20H2 are static tables with no data
    object at all: they were refused as "not a Sleep Study report";
  - people label the WRT logs they attach (HrP1_WiFiLog--...): those logs were
    not seen.

The fixtures are written here, small, in the shape of those files.
"""
import os
import shutil
import tempfile
import unittest
from datetime import datetime

from services import sleepstudy_analyzer as ssa
from services import sleepstudy_input, sleepstudy_legacy
from services import sleepstudy_pipeline as sp


def _write(folder, name, text):
    path = os.path.join(folder, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


class _TempDir(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ss_inputs_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)


# ── Hex values in the current report ──────────────────────────────────────────

_SPR_PAGE = """<html><head><title>System Power Report</title><script>
var LocalSprData = {"ReportInformation":{"UtcOffset":180},"ScenarioInstances":[
{"SessionId":21,"Type":2,"OnAc":false,"Duration":600000000,
 "EntryTimestampLocal":"2021-10-11T14:28:35Z","EntryTimestamp":"2021-10-11T11:28:35Z",
 "Metadata":{"Values":[%s]}}]};
var other = 0x10;  // the page's own script, after the data
</script></head><body></body></html>"""


class TestHexValuesInReport(_TempDir):

    def _load(self, values):
        return ssa.load_sleepstudy(_write(self.dir, "sleepstudy-report.html", _SPR_PAGE % values))

    def _values(self, values):
        session = self._load(values)["ScenarioInstances"][0]
        return {v["Key"]: v["Value"] for v in session["Metadata"]["Values"]}

    def test_hex_values_are_read_as_the_numbers_they_are(self):
        got = self._values('{"Key":"EventLog.BootAppCheckpoint","Value":0x0},'
                           '{"Key":"EventLog.Checkpoint","Value":0x1F},'
                           '{"Key":"Info.SwLowPowerStateTime","Value":3000000000}')
        self.assertEqual(got, {"EventLog.BootAppCheckpoint": 0, "EventLog.Checkpoint": 31,
                               "Info.SwLowPowerStateTime": 3000000000})

    def test_text_that_looks_like_hex_is_left_alone(self):
        got = self._values('{"Key":"Flags","Value":0xA},'
                           '{"Key":"Note","Value":"status: 0x10, \\"quoted\\" and don\'t"}')
        self.assertEqual(got, {"Flags": 10, "Note": 'status: 0x10, "quoted" and don\'t'})

    def test_a_string_quoted_the_javascript_way_is_still_a_string(self):
        got = self._values("{\"Key\":\"EventLog.BootAppCheckpoint\",\"Value\":'0x0'}")
        self.assertEqual(got, {"EventLog.BootAppCheckpoint": "0x0"})

    def test_a_report_with_hex_values_is_analysed(self):
        payload = self._load('{"Key":"EventLog.Checkpoint","Value":0x0},'
                             '{"Key":"Info.SwLowPowerStateTime","Value":3000000000}')
        session = payload["ScenarioInstances"][0]
        self.assertEqual(ssa.compute_drip_percentages(session), (50.0, None))

    def test_a_page_that_is_broken_some_other_way_still_fails(self):
        with self.assertRaises(ValueError):
            self._load('{"Key":"a","Value":}')


# ── The older, static report ──────────────────────────────────────────────────

def _summary_row(sid, date, clock, hms, state, charge, sw, hw, level="low"):
    low = (f'<td class="percentLowPowerStateTime"> SW: {sw}% </td>'
           f'<td class="percentLowPowerStateTime"> HW: {hw}% </td>' if sw is not None else
           '<td class="percentLowPowerStateTime" colspan="2"><xsl-text>-</xsl-text></td>')
    state_cell = f'<td class="state">{state}</td>' if state is not None else ""
    return (f'<tr class="row-{level}"><td class="centered">'
            f'<a href="#connected-standby-session-{sid}" class="row-link">{sid}</a></td>'
            f'<td class="dateTime"><span class="date">{date} </span><span class="time">{clock}</span></td>'
            f'<td class="hms">{hms}</td>{state_cell}<td class="nullValue">-</td><td class="nullValue">-</td>'
            f'<td class="nullValue">-</td><td class="chargeOrDrain">{charge}</td>{low}'
            f'<td class="mw">98% </td><td class="blank"></td></tr>')


def _container(level, name, inner="", ident=""):
    ident = f' id="{ident}"' if ident else ""
    return (f'<div class="analysis-container analysis-{level}"{ident}><h1><span class="expander">+ </span>'
            f'{name} </h1><div class="analysis-body-collapsed">{inner}</div></div>')


def _active(percent, hms):
    return ('<table class="defs"><tr><td class="label">% ACTIVE TIME</td><td class="label">ACTIVE TIME</td></tr>'
            f'<tr><td class="percent">{percent}% </td><td class="center">{hms}</td></tr></table>')


_WIFI = "Intel(R) Wi-Fi 6 AX201 160MHz (\\_SB.PCI0.CNVW)"

_DETAIL_44 = (
    '<a name="connected-standby-session-44"/><div class="scroll-top-button">Top</div>'
    '<h3> System Power State:  Sleep</h3>'
    '<div class="scenario-details-collapsed" id="details-44"><table class="defs">'
    '<tr><td class="label">REMAINING CHARGE CAPACITY AT ENTRY</td><td>32190 mWh </td></tr>'
    '<tr><td class="label">FULL CHARGE CAPACITY AT ENTRY</td><td>51,600 mWh </td></tr>'
    '<tr><td class="label">REMAINING CHARGE CAPACITY AT EXIT</td><td>32115 mWh </td></tr>'
    '<tr><td class="label">CS ENTER REASON</td><td>11 (Screen Off Request)</td></tr>'
    '<tr><td class="label">CS EXIT REASON</td><td>31 (Input Keyboard)</td></tr></table>'
    '<table><tr><th align="left">HIBERNATE SETTINGS</th></tr>'
    '<tr><td class="label" colspan="16">HIBERNATE ENABLED</td><td>YES</td></tr></table></div>'
    '<h4>Top Offenders</h4><table class="top-blocker"><thead><tr><th> NAME </th><th> TYPE </th>'
    '<th> % ACTIVE TIME </th><th> ACTIVE TIME </th></tr></thead><tbody>'
    f'<tr class="row-high"><td><a href="#offender-1-1" class="top-active-link row-link">{_WIFI}</a></td>'
    '<td class="center">Fx Device</td><td class="percent">49% </td><td class="center">0:04:54</td></tr>'
    '<tr class="row-moderate"><td><a href="#offender-1-2" class="top-active-link row-link">PLM Phase</a></td>'
    '<td class="center">PDC Phase</td><td class="percent">6% </td><td class="center">0:00:36</td></tr>'
    '</tbody></table>'
    + _container("low", "Activators", _container("low", "Lock Screen", _active(0, "0:00:00"), "offender-1-12"))
    + _container("high", "Fx Devices", _container(
        "high", _WIFI,
        _active(49, "0:04:54") + _container("info", "NDIS", _active(14, "0:01:24"), "offender-1-30"),
        "offender-1-1"))
    + _container("info", "DRIPS Wake Sources",
                 '<table class="pdc-phases"><thead><th>WAKE SOURCE</th><th>WAKE TYPE</th><th>COUNT</th></thead>'
                 '<tbody><tr class="row-info"><td>Timer(Name:Index): WinLogon:0</td>'
                 '<td class="center">TIMER</td><td class="center">3</td></tr></tbody></table>')
)


def _os_state(sid, ac):
    return (f'<a name="connected-standby-session-{sid}"/><h3> System Power State:  Sleep</h3>'
            + _container("info", "Detailed OS State Data",
                         '<table class="pdc-phases"><thead><th>Name</th><th>Value</th></thead><tbody>'
                         f'<tr class="row-info"><td class="center">PowerStateAc</td><td class="center">{ac}</td></tr>'
                         '</tbody></table>'))


def _legacy_page(rows, details, title="System Power Report", graph=""):
    state = "<th>STATE</th>" if 'class="state"' in rows else ""
    return (
        f'﻿<html><head><title>{title}</title><script>\n'
        f'    drainGraphData = [\n{graph}\n      ];\n</script></head>'
        f'<body><h1>{title}</h1><table class="defs"><col/>'
        '<tr><td class="label">\n  COMPUTER NAME\n </td><td>DESKTOP-IIPDFU4</td></tr>'
        '<tr><td class="label"> SYSTEM PRODUCT NAME </td><td>Dell Inc. Inspiron 5400 2n1</td></tr>'
        '<tr><td class="label"> BIOS </td><td>0.2.4 01/22/2020</td></tr>'
        '<tr><td class="label"> OS BUILD </td><td>18362.1.amd64fre.19h1_release.190318-1202</td></tr>'
        '<tr><td class="label"> REPORT TIME </td><td><span>2020-02-17 </span><span>03:10:00</span></td></tr>'
        '</table><canvas id="drain-graph" width="864" height="400"> </canvas>'
        '<input type="radio" name="session" id="is_all_session" value="All" checked=""/><label>All</label>'
        '<table id="summary-table"><colgroup><col style="width: 2em"/></colgroup><thead><tr><th></th>'
        f'<th>START TIME</th><th>DURATION</th>{state}<th colspan="2">ENERGY CHANGE</th></tr></thead>'
        f'{rows}</table>{details}</body></html>')


class TestLegacyStaticReport(_TempDir):

    def _page(self):
        rows = (_summary_row(43, "2020-02-16", "23:50:00", "0:05:00", "Active", "Drain", None, None, "neutral")
                + _summary_row(44, "", "23:55:00", "0:10:00", "Sleep", "Drain", 38, 0, "high")
                + _summary_row(45, "2020-02-17", "00:05:00", "0:19:02", "Modern Standby", "Charge", 94, 94)
                + _summary_row(46, "", "00:24:02", "1.02:00:00", "Screen Off", "-", 99, 98))
        return _legacy_page(rows, _DETAIL_44 + _os_state(45, 1))

    def _sessions(self, page=None):
        payload = sleepstudy_legacy.parse_legacy_report(page or self._page())
        return {s["SessionId"]: s for s in payload["ScenarioInstances"]}

    def test_it_is_recognised_by_content_and_resolved_as_a_report(self):
        path = _write(self.dir, "20200217_report.html", self._page())
        self.assertEqual(sleepstudy_input.report_kind(path), "html")
        self.assertEqual(sleepstudy_input.resolve(path)["report"], path)
        self.assertEqual(sleepstudy_input.resolve(self.dir)["report"], path)

    def test_other_pages_are_still_not_reports(self):
        for name, text in (
            ("WIFI-1_Report.html", "<html><head><title>WIFI 1 Report</title></head><body>"
                                   "Sleep Study says SW DRIPS 38%</body></html>"),
            ("power.html", "<html><head><title>System Power Report</title></head><body></body></html>"),
        ):
            with self.subTest(name=name):
                self.assertEqual(sleepstudy_input.report_kind(_write(self.dir, name, text)), "")
        with self.assertRaises(ValueError):
            ssa.load_sleepstudy(os.path.join(self.dir, "power.html"))

    def test_sessions_carry_their_times_type_and_power_source(self):
        s = self._sessions()
        self.assertEqual([s[i]["Type"] for i in (43, 44, 45, 46)], [0, 2, 2, 1])
        # The date is printed once per day; the rows under it inherit it.
        self.assertEqual((s[44]["EntryTimestampLocal"], s[44]["ExitTimestampLocal"]),
                         ("2020-02-16T23:55:00Z", "2020-02-17T00:05:00Z"))
        self.assertEqual(s[45]["EntryTimestampLocal"], "2020-02-17T00:05:00Z")
        self.assertEqual(s[44]["Duration"], 600 * 1_000_000)
        self.assertEqual(s[46]["Duration"], 26 * 3600 * 1_000_000)       # "1.02:00:00" is a day and two hours
        self.assertEqual([s[i]["OnAc"] for i in (44, 45)], [False, True])
        self.assertNotIn("EntryTimestamp", s[44])                        # the page holds no UTC

    def test_drips_come_from_the_percent_the_page_shows(self):
        s = self._sessions()
        self.assertEqual(ssa.compute_drip_percentages(s[44]), (38.0, 0.0))
        self.assertEqual(ssa.compute_drip_percentages(s[45]), (94.0, 94.0))
        self.assertEqual(ssa.compute_drip_percentages(s[43]), (None, None))

    def test_top_offenders_and_blocker_groups(self):
        s = self._sessions()[44]
        self.assertEqual([(b["Name"], b["Type"], b["ActivityLevel"], b["ActiveTimePercent"], b["ActiveTime"])
                          for b in s["TopBlockers"]],
                         [(_WIFI, "Fx Device", 3, 49.0, 294 * 10_000_000),
                          ("PLM Phase", "PDC Phase", 2, 6.0, 36 * 10_000_000)])
        groups = {g["Name"]: g for g in s["BlockerGroups"]}
        self.assertEqual(sorted(groups), ["Activators", "DRIPS Wake Sources", "FX Devices"])
        wifi = groups["FX Devices"]["Blockers"][0]
        self.assertEqual((wifi["Name"], wifi["ActivityLevel"], wifi["ActiveTimePercent"]), (_WIFI, 3, 49.0))
        self.assertEqual([(c["Name"], c["ActiveTime"]) for c in wifi["Children"]], [("NDIS", 84 * 10_000_000)])
        self.assertEqual(groups["DRIPS Wake Sources"]["Metadata"]["Values"],
                         [{"Key": "Timer(Name:Index): WinLogon:0", "Value": "WAKE TYPE=TIMER, COUNT=3"}])
        self.assertIsNone(self._sessions()[45]["TopBlockers"])

    def test_session_details_are_kept_under_the_names_the_analysis_reads(self):
        s = self._sessions()[44]
        self.assertEqual((ssa.get_meta_value(s, "Info.EnterReason"), ssa.get_meta_value(s, "Info.ExitReason")),
                         ("Screen Off Request", "Input Keyboard"))
        self.assertEqual((ssa.get_meta_value(s, "Battery.EntryRemainingCapacity"),
                          ssa.get_meta_value(s, "Battery.EntryFullChargeCapacity"),
                          ssa.get_meta_value(s, "Battery.ExitRemainingCapacity")), (32190, 51600, 32115))
        self.assertEqual(ssa.get_meta_value(s, "HIBERNATE ENABLED"), "YES")

    def test_the_bad_wifi_session_is_found_like_in_the_current_report(self):
        path = _write(self.dir, "sleepstudy-report.html", self._page())
        got = ssa.collect_sessions(path)
        self.assertEqual((got["total_sessions"], got["qualifying_count"], got["device"]), (4, 1, ssa.DEVICE_WIFI))
        session = got["sessions"][0]
        self.assertEqual((session["session_id"], session["issue_time"], session["sw_drip_pct"]),
                         (44, "02/16/2020 23:55:00", 38.0))
        summary = ssa.build_session_summary(ssa.load_sleepstudy(path)["ScenarioInstances"][1],
                                            ssa.extract_wifi_content(ssa.load_sleepstudy(path)["ScenarioInstances"][1]))
        self.assertIn("BATTERY (drain)", summary)
        self.assertIn("[HIGH] " + _WIFI, summary)

    def test_report_and_system_information(self):
        payload = sleepstudy_legacy.parse_legacy_report(self._page())
        self.assertEqual(payload["ReportInformation"],
                         {"SourceFormat": "html_static", "UtcOffset": None, "ReportTime": "2020-02-17 03:10:00"})
        self.assertEqual(payload["SystemInformation"]["ComputerName"], "DESKTOP-IIPDFU4")
        self.assertEqual((payload["SystemInformation"]["BIOSVersion"], payload["SystemInformation"]["BIOSDate"]),
                         ("0.2.4", "01/22/2020"))

    def test_power_source_the_os_recorded_wins_then_the_energy_column_then_the_graph(self):
        rows = (_summary_row(1, "2020-02-17", "01:00:00", "0:10:00", "Sleep", "Charge", 50, 50)
                + _summary_row(2, "", "02:00:00", "0:10:00", "Sleep", "-", 50, 50)
                + _summary_row(3, "", "03:00:00", "0:10:00", "Sleep", "-", 50, 50)
                + _summary_row(4, "", "04:00:00", "0:10:00", "Sleep", "-", 50, 50)
                + _summary_row(5, "", "05:00:00", "0:10:00", "Sleep", "Drain (dozed to hibernate)", 50, 50))
        graph = ('{ x0: "2020-02-17T02:00:00", x1: "2020-02-17T02:10:00", y0: 0.9, y1: 0.89, type: 2},\n'
                 '{ x0: "2020-02-17T03:00:00", x1: "2020-02-17T03:10:00", y0: 1, y1: 1, type: 6},')
        s = self._sessions(_legacy_page(rows, _os_state(1, 0), graph=graph))
        self.assertEqual({i: s[i]["OnAc"] for i in s},
                         {1: False,     # the OS says battery, whatever the energy column implies
                          2: False,     # "-", drawn solid in the graph: battery
                          3: True,      # "-", drawn dotted: AC
                          4: True,      # nothing says: not flagged as a drain
                          5: False})

    def test_the_2016_page_lists_connected_standby_sessions_only(self):
        row = ('<tr class="row-high"><td class="centered"><a href="#connected-standby-session-2" '
               'class="row-link">2</a></td><td class="dateTime"><span class="date">2016-11-23 </span>'
               '<span class="time">09:41:56</span></td><td class="hms">4:00:05</td><td class="mw">3,452 mWh </td>'
               '<td class="mw">6% of battery </td><td class="mw">863 mW </td><td class="chargeOrDrain">Drain</td>'
               '<td class="percentLowPowerStateTime">99% </td><td class="percentLowPowerStateTime"> HW: 93% </td>'
               '<td class="blank"></td></tr>')
        page = _legacy_page(row, '<a name="connected-standby-session-2"/>', title="Sleep Study")
        self.assertTrue(sleepstudy_legacy.is_legacy_report_text(page))
        s = self._sessions(page)[2]
        self.assertEqual((s["Type"], s["OnAc"], s["Duration"]), (2, False, 14405 * 1_000_000))
        sw, hw = ssa.compute_drip_percentages(s)
        self.assertEqual((round(sw, 6), round(hw, 6)), (99.0, 93.0))


# ── Driver logs with a label in front of their name ───────────────────────────

class TestLabelledWifiLogs(_TempDir):

    def _log(self, name, last_clock, first_clock=None):
        """A WiFiLog whose first line is stamped when its name says it was
        opened (WRT's own behaviour), unless `first_clock` says otherwise."""
        if first_clock is None:
            hh, mi, ss, ms = name.split("WiFiLog--")[1].split("--")[0].split("-")
            first_clock = f"{hh}:{mi}:{ss}:{ms}"
        return _write(self.dir, name, f"1\t{first_clock}\tfirst\n2\t{last_clock}\tlast\n")

    def _wifi(self):
        found, warnings = sp.discover_driver_logs(self.dir)
        return {os.path.basename(s.path): s for s in found.get(ssa.DEVICE_WIFI, [])}, warnings

    def test_a_labelled_wifilog_is_a_wifilog(self):
        self._log("HrP1_WiFiLog--11-20-49-174--14-10-2021--00001.LOG", "11:45:00:000")
        self._log("Connected_WiFiLog--09-00-00-000--15-10-2021--00001.LOG", "09:30:00:000")
        self._log("after-fix WiFiLog--08-00-00-000--16-10-2021--00001.LOG", "08:10:00:000")
        segments, warnings = self._wifi()
        self.assertEqual(warnings, [])
        self.assertEqual({name: (s.start, s.end) for name, s in segments.items()}, {
            "HrP1_WiFiLog--11-20-49-174--14-10-2021--00001.LOG":
                (datetime(2021, 10, 14, 11, 20, 49, 174000), datetime(2021, 10, 14, 11, 45)),
            "Connected_WiFiLog--09-00-00-000--15-10-2021--00001.LOG":
                (datetime(2021, 10, 15, 9), datetime(2021, 10, 15, 9, 30)),
            "after-fix WiFiLog--08-00-00-000--16-10-2021--00001.LOG":
                (datetime(2021, 10, 16, 8), datetime(2021, 10, 16, 8, 10)),
        })
        self.assertEqual(len(sleepstudy_input.find_driver_logs(self.dir)), 3)

    def test_each_label_is_its_own_capture(self):
        # Two machines' logs in one folder: one's file does not end where the
        # other's begins, only where its own next file begins.
        self._log("HrP1_WiFiLog--11-20-49-174--14-10-2021--00001.LOG", "11:39:00:000")
        self._log("HrP1_WiFiLog--11-40-00-000--14-10-2021--00002.LOG", "12:24:38:000")
        self._log("TyP_WiFiLog--10-56-30-253--14-10-2021--00001.LOG", "11:58:00:000")
        segments, _ = self._wifi()
        ends = {name.split("_")[0] + name[-9:-4]: s.end for name, s in segments.items()}
        self.assertEqual(ends, {"HrP100001": datetime(2021, 10, 14, 11, 40),
                                "HrP100002": datetime(2021, 10, 14, 12, 24, 38),
                                "TyP00001": datetime(2021, 10, 14, 11, 58)})

    def test_wrt_own_names_roll_over_as_before(self):
        self._log("WiFiLog--10-00-00-000--14-10-2021--00001.LOG", "10:29:00:000")
        self._log("WiFiLog--10-30-00-000--14-10-2021--00002.LOG", "10:50:00:000")
        segments, _ = self._wifi()
        self.assertEqual([(s.start, s.end, s.end_from.split(" (")[0]) for s in segments.values()],
                         [(datetime(2021, 10, 14, 10), datetime(2021, 10, 14, 10, 30), "next file's name"),
                          (datetime(2021, 10, 14, 10, 30), datetime(2021, 10, 14, 10, 50), "last line of the file")])

    def test_other_files_are_not_taken_for_wifilogs(self):
        for name in ("WiFiLog-notes.LOG", "MyWiFiLog--10-00-00-000--14-10-2021--00001.LOG",
                     "HrP1_WiFiLog--10-00-00-000--14-10-2021--00001.LOG.bak"):
            self._log(name, "10:30:00:000", "10:00:00:000")
        segments, _ = self._wifi()
        self.assertEqual(segments, {})

    def test_a_name_in_utc_is_moved_to_the_clock_of_the_lines(self):
        # WRT up to about mid-2021 (WIFI-130891, a UTC+3 machine): the file is
        # named 16-43-01-487 and opens with a line stamped 19:43:01:487. The
        # bug's own analysis says "the log starts at 19:43:01".
        self._log("WiFiLog--16-43-01-487--16-06-2021--00001.LOG", "19:59:55:490", "19:43:01:487")
        segments, _ = self._wifi()
        (seg,) = segments.values()
        self.assertEqual((seg.start, seg.end),
                         (datetime(2021, 6, 16, 19, 43, 1, 487000), datetime(2021, 6, 16, 19, 59, 55, 490000)))
        self.assertIn("moved +3h", seg.start_from)
        self.assertIn("19:43:01", seg.start_from)
        self.assertEqual([t for t, _ in sp._iter_wifilog(seg)],
                         [datetime(2021, 6, 16, 19, 43, 1, 487000), datetime(2021, 6, 16, 19, 59, 55, 490000)])

    def test_the_move_crosses_midnight_either_way(self):
        for name, first, last, start, end in (
            # UTC-7: named on the 15th (UTC), written on the evening of the 14th.
            ("WiFiLog--02-10-00-000--15-03-2019--00001.LOG", "19:10:00:004", "19:40:00:000",
             datetime(2019, 3, 14, 19, 10), datetime(2019, 3, 14, 19, 40)),
            # UTC+8: named on the 16th (UTC), written after midnight on the 17th.
            ("WiFiLog--16-43-00-000--16-10-2018--00001.LOG", "00:43:00:000", "01:00:00:000",
             datetime(2018, 10, 17, 0, 43), datetime(2018, 10, 17, 1, 0)),
            # UTC+5:30
            ("WiFiLog--08-00-00-000--02-05-2021--00001.LOG", "13:30:00:000", "13:45:00:000",
             datetime(2021, 5, 2, 13, 30), datetime(2021, 5, 2, 13, 45)),
        ):
            with self.subTest(name=name):
                path = self._log(name, last, first)
                (seg,) = sp.discover_driver_logs(path)[0][ssa.DEVICE_WIFI]
                self.assertEqual((seg.start, seg.end), (start, end))
                self.assertEqual([t for t, _ in sp._iter_wifilog(seg)][0].replace(microsecond=0), start)
                os.remove(path)

    def test_rolling_files_named_in_utc_still_hand_over(self):
        self._log("WiFiLog--16-43-01-487--16-06-2021--00001.LOG", "19:59:59:000", "19:43:01:487")
        self._log("WiFiLog--17-00-00-000--16-06-2021--00002.LOG", "20:20:00:000", "20:00:00:001")
        segments, _ = self._wifi()
        self.assertEqual([(s.start, s.end) for s in segments.values()],
                         [(datetime(2021, 6, 16, 19, 43, 1, 487000), datetime(2021, 6, 16, 20, 0)),
                          (datetime(2021, 6, 16, 20, 0), datetime(2021, 6, 16, 20, 20))])

    def test_a_name_in_the_lines_own_clock_is_kept(self):
        for first in ("10:00:00:000",      # WRT today: name and first line agree
                      "10:07:30:000",      # a quiet driver: the first line came late
                      "13:20:00:000"):     # some other difference: not a UTC offset
            with self.subTest(first=first):
                path = self._log("WiFiLog--10-00-00-000--14-10-2021--00001.LOG", "14:00:00:000", first)
                (seg,) = sp.discover_driver_logs(path)[0][ssa.DEVICE_WIFI]
                self.assertEqual((seg.start, seg.start_from), (datetime(2021, 10, 14, 10), "file name"))
                os.remove(path)

    def test_one_labelled_file_stands_for_its_folder(self):
        first = self._log("HrP1_WiFiLog--11-20-49-174--14-10-2021--00001.LOG", "11:39:00:000")
        self._log("HrP1_WiFiLog--11-40-00-000--14-10-2021--00002.LOG", "12:24:38:000")
        found, _ = sp.discover_driver_logs(first)
        self.assertEqual(len(found.get(ssa.DEVICE_WIFI, [])), 2)


if __name__ == "__main__":
    unittest.main()
