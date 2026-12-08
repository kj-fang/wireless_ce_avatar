"""
Counts over a whole Intel Wi-Fi driver-log excerpt, computed in code.

The agent reads each skill's matched lines through a capped payload (a few
hundred lines out of thousands), so it cannot count suspend/resume cycles,
wake reasons or command rates itself without extrapolating from the first
few cycles. These numbers are computed here over every line of the excerpt
and handed to it as facts; the lines it reads stay the evidence.

Works on the excerpt format the pipeline writes (MM/DD/YYYY-HH:MM:SS.mmm
message) for both decoded Wi-Fi driver ETLs and WRT WiFiLogs, which log the
same messages:
    OS issued D0 Exit ... TargetState=<4>        (suspend)
    OS issued D0 Entry ... PreviousState=<4>     (resume)
    SUSPEND / RESUME FLOW STARTED / FINISHED      (driver flow time)
    Wakeup due to: WAKEUP_BY_...                  (wake reason)
    Got Command (M1 Message) NAME[n][0x..]        (an OS command)
    Completing OID ... for Command NAME... = 0x.. (its completion status)
    ROAM_REASON_..., ScanTrigger N                (roams and scans)
Standard library only.
"""
from __future__ import annotations

import re
import statistics
from bisect import bisect_right
from datetime import datetime
from typing import Optional

_STAMP = re.compile(r"^(\d\d)/(\d\d)/(\d{4})-(\d\d):(\d\d):(\d\d)\.(\d{3}) ")
_D0_EXIT = re.compile(r"OS issued D0 Exit\b")
_D0_ENTRY = re.compile(r"OS issued D0 Entry\b")
_FLOW = re.compile(r"#\s*-+\s*(SUSPEND|RESUME) FLOW (STARTED|FINISHED)")
_WAKE = re.compile(r"Wakeup due to:\s*([A-Z0-9_]+)")
_COMMAND = re.compile(r"Got Command \(M1 Message\)\s+([A-Z][A-Z0-9_]+)\[\d+\]\[(0x[0-9A-Fa-f]+)\]")
_COMPLETE = re.compile(r"Completing OID .*?for Command\s+([A-Z][A-Z0-9_]+)\[.*?=\s*(0x[0-9A-Fa-f]+)")
_ROAM = re.compile(r"\b(ROAM_REASON_[A-Z0-9_]+)")
_SCAN = re.compile(r"\bTASK_SCAN\b.*?ScanTrigger[^0-9]{0,3}(\d+)")
TOP_COMMANDS = 10
# Commands closer than this are one burst (they often come in pairs); the
# cadence a person cares about is between bursts.
BURST_GAP_S = 1.0
# One roam logs its reason on several lines: mentions this close are one roam.
ROAM_DEDUP_S = 2.0


def _time(line: str) -> Optional[datetime]:
    m = _STAMP.match(line)
    if not m:
        return None
    mo, d, y, hh, mm, ss, ms = (int(x) for x in m.groups())
    return datetime(y, mo, d, hh, mm, ss, ms * 1000)


def _spread(values: list[float]) -> dict:
    if not values:
        return {}
    return {"min": round(min(values), 3), "median": round(statistics.median(values), 3),
            "max": round(max(values), 3)}


def _once(stamped: list, capture_starts: Optional[list] = None) -> list:
    """The excerpt's (time, text) lines with what two captures both hold
    taken once. `stamped` holds (line number in the file, time, text).

    An excerpt cut from captures that overlap is written capture by capture
    (sleepstudy_pipeline.write_excerpt): the minutes both cover are in it
    twice, line for line, and every count over them would be double. A line
    (same time, same text) that an earlier capture already gave is the same
    event. A line one capture holds twice is two events and stays two.

    `capture_starts` are the file's line numbers at which a capture starts,
    as write_excerpt reports them. Without them (an excerpt from elsewhere) a
    time that goes back is taken as the next capture: right unless the next
    capture starts at the very time the one before it ends."""
    starts = sorted(set(capture_starts)) if capture_starts is not None else None
    kept, given = [], {}
    in_capture: dict = {}
    capture = previous = None
    for number, t, text in stamped:
        if starts is not None:
            now_in = bisect_right(starts, number)
            if now_in != capture:
                capture, in_capture = now_in, {}
        elif previous is not None and t < previous:
            in_capture = {}
        previous = t
        pair = (t, text)
        in_capture[pair] = in_capture.get(pair, 0) + 1
        if in_capture[pair] > given.get(pair, 0):
            given[pair] = in_capture[pair]
            kept.append(pair)
    return kept


def compute(path: str, capture_starts: Optional[list] = None, gaps: Optional[list] = None) -> dict:
    """The counts over the excerpt at `path`; {} when it holds none of the
    messages above (e.g. a Bluetooth log). `capture_starts`: where each
    capture's lines start in the file (write_excerpt's "capture_starts").

    `gaps`: the (from, to) times inside the excerpt that no capture covers
    (sleepstudy_pipeline.capture_gaps). What happened there is not known -
    not that the device slept, not that it stayed awake - so nothing is
    measured across one: a D0 Exit before a gap is not paired with the D0
    Entry after it, a flow is not timed across it, and the time in D0 is
    counted only inside the stretches on either side."""
    # Lines with the same number are in one stretch the captures cover whole.
    gap_ends = sorted(b for _a, b in (gaps or ()))

    def stretch(t: datetime) -> int:
        return bisect_right(gap_ends, t)

    first = last = None
    edges: dict = {}                  # stretch -> [its first line, its last line]
    at = None
    exits, entries, wakes = [], [], {}
    flows = {"SUSPEND": [], "RESUME": []}
    started = {}
    commands: dict = {}
    failures: dict = {}
    roams: dict = {}
    scans: dict = {}
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return {}
    with fh:
        stamped = [(number, t, line.rstrip("\r\n"))
                   for number, (t, line) in enumerate((_time(line), line) for line in fh)
                   if t is not None]
    # An excerpt cut from captures that overlap is written capture by capture
    # (sleepstudy_pipeline.write_excerpt), so what they share is in it twice
    # (_once) and its lines are not in time order across them. Every count
    # below is over time - the span, the time in D0, a suspend with its
    # completion, the gaps between commands - so the lines are taken in time
    # order (a stable sort: one capture's lines keep theirs).
    stamped = _once(stamped, capture_starts)
    stamped.sort(key=lambda pair: pair[0])
    known = False                     # one of the messages above was seen
    for t, line in stamped:
        first = first or t
        last = t
        here = stretch(t)
        if here != at:
            at, started = here, {}    # a flow begun before a gap is not timed by an end after it
        edges.setdefault(here, [t, t])[1] = t
        if _D0_EXIT.search(line):
            exits.append(t)
        elif _D0_ENTRY.search(line):
            entries.append(t)
        m = _FLOW.search(line)
        if m:
            known = True
            kind, step = m.groups()
            if step == "STARTED":
                started[kind] = t
            elif kind in started:
                flows[kind].append((t - started.pop(kind)).total_seconds())
        m = _WAKE.search(line)
        if m:
            wakes[m.group(1)] = wakes.get(m.group(1), 0) + 1
        m = _COMMAND.search(line)
        if m:
            name = f"{m.group(1)} [{m.group(2)}]"
            commands.setdefault(name, []).append(t)
        m = _COMPLETE.search(line)
        if m:
            known = True
        if m and int(m.group(2), 16) != 0:
            key = f"{m.group(1)} = {m.group(2)}"
            failures[key] = failures.get(key, 0) + 1
        m = _ROAM.search(line)
        if m:
            seen = roams.setdefault(m.group(1), [])
            if not seen or (t - seen[-1]).total_seconds() > ROAM_DEDUP_S:
                seen.append(t)
        m = _SCAN.search(line)
        if m:
            scans[m.group(1)] = scans.get(m.group(1), 0) + 1
    # (A window with only roams, scans or a suspend / resume flow is still a
    # Wi-Fi driver log: its counts are given, not dropped.)
    if first is None or not (exits or entries or commands or wakes or roams or scans or known):
        return {}

    # Each D0 Exit paired with the next D0 Entry of the same stretch: one stay
    # in D3. (Across a gap the Entry need not be that Exit's: the device can
    # have resumed and suspended again where no capture looked.)
    events = sorted([(t, "exit") for t in exits] + [(t, "entry") for t in entries])
    d3, open_exit, at = [], None, None
    transitions: dict = {}            # stretch -> its transitions, in time order
    for t, kind in events:
        here = stretch(t)
        if here != at:
            at, open_exit = here, None
        transitions.setdefault(here, []).append((t, kind))
        if kind == "exit":
            open_exit = open_exit or t
        elif open_exit is not None:
            d3.append((t - open_exit).total_seconds())
            open_exit = None
    span = (last - first).total_seconds()
    # Time in D0 inside the excerpt, stretch by stretch. A stretch's first
    # transition says which state it starts in (D0 before a D0 Exit, D3 before
    # a D0 Entry); the device is in D3 between an Exit and the next Entry. A
    # stretch without any transition does not say: it can lie wholly between
    # an Exit and its Entry (the driver logs wake messages there too). So the
    # time in D0 is counted over the stretches that show the state
    # (d0_known_s), and is unknown (None) when none does - not "all of it".
    d0_seconds: Optional[float] = None
    d0_known = 0.0
    for here, own in transitions.items():
        lo, hi = edges[here]
        in_d0 = own[0][1] == "exit"
        seconds, mark = 0.0, lo
        for t, kind in own:
            if kind == "exit" and in_d0:
                seconds += (t - mark).total_seconds()
                in_d0 = False
            elif kind == "entry" and not in_d0:
                mark, in_d0 = t, True
        if in_d0:
            seconds += (hi - mark).total_seconds()
        d0_seconds = (d0_seconds or 0.0) + seconds
        d0_known += (hi - lo).total_seconds()

    ranked = sorted(commands.items(), key=lambda kv: -len(kv[1]))
    top = []
    for name, times in ranked[:TOP_COMMANDS]:
        bursts = [times[0]]
        for a, b in zip(times, times[1:]):
            if (b - a).total_seconds() > BURST_GAP_S:
                bursts.append(b)
        # (not across a gap: commands can have come where no capture looked)
        between = [(b - a).total_seconds() for a, b in zip(bursts, bursts[1:]) if stretch(a) == stretch(b)]
        top.append({"command": name, "count": len(times), "bursts": len(bursts),
                    "first": times[0].strftime("%H:%M:%S"), "last": times[-1].strftime("%H:%M:%S"),
                    "median_interval_s": round(statistics.median(between), 1) if between else None})
    return {
        "from": first.strftime("%m/%d/%Y %H:%M:%S"), "to": last.strftime("%m/%d/%Y %H:%M:%S"),
        "span_s": round(span, 1),
        "d0_exits": len(exits), "d0_entries": len(entries),
        "d3_stays": len(d3), "d3_seconds": _spread(d3), "d3_total_s": round(sum(d3), 1),
        "d0_seconds_in_excerpt": round(d0_seconds, 1) if d0_seconds is not None else None,
        # The time over which the state is known, and the share of THAT spent in D0.
        "d0_known_s": round(d0_known, 1) if d0_seconds is not None else None,
        "d0_share_pct": (round(100 * d0_seconds / d0_known, 1)
                         if d0_seconds is not None and d0_known > 0 else None),
        "capture_gaps": [{"from": a.strftime("%m/%d/%Y %H:%M:%S"), "to": b.strftime("%m/%d/%Y %H:%M:%S")}
                         for a, b in sorted(gaps or ()) if a < last and b > first],
        "suspend_flow_s": _spread(flows["SUSPEND"]), "resume_flow_s": _spread(flows["RESUME"]),
        "wake_reasons": dict(sorted(wakes.items(), key=lambda kv: -kv[1])),
        "os_commands_total": sum(len(v) for v in commands.values()),
        "os_commands_distinct": len(commands),
        "top_os_commands": top,
        "failed_completions": dict(sorted(failures.items(), key=lambda kv: -kv[1])[:10]),
        "roam_reasons": dict(sorted(((k, len(v)) for k, v in roams.items()), key=lambda kv: -kv[1])),
        "scan_triggers": dict(sorted(scans.items(), key=lambda kv: -kv[1])),
    }


def to_text(stats: dict) -> str:
    """The counts as lines an agent (or a person) reads."""
    if not stats:
        return ""
    def spread(s):
        return f"min {s['min']} s / median {s['median']} s / max {s['max']} s" if s else "none"
    d0, known = stats["d0_seconds_in_excerpt"], stats.get("d0_known_s")
    # (counts stored before d0_known_s: the state was taken as known throughout)
    partly = d0 is not None and known is not None and known + 0.05 < stats["span_s"]
    capture_gaps = stats.get("capture_gaps") or []
    lines = [
        f"Excerpt {stats['from']} → {stats['to'][11:]} ({stats['span_s']} s).",
        f"D0 Exit (suspend) {stats['d0_exits']}, D0 Entry (resume) {stats['d0_entries']}; "
        f"paired D3 stays {stats['d3_stays']}: {spread(stats['d3_seconds'])}, total {stats['d3_total_s']} s.",
        ("Time in D0 inside the excerpt: unknown - the excerpt has no D0 Exit / D0 Entry, so it "
         "does not show whether the device was in D0 or in D3 (do not read it as time in D0)."
         if d0 is None else
         f"Time in D0 inside the excerpt: {d0} s of the {known} s over which the log shows the power "
         f"state" + (f" ({stats['d0_share_pct']}% of them)" if stats["d0_share_pct"] is not None else "")
         + f"; for the other {round(stats['span_s'] - known, 1)} s it is not known."
         if partly else
         f"Time in D0 inside the excerpt: {d0} s"
         + (f" ({stats['d0_share_pct']}%)." if stats['d0_share_pct'] is not None else ".")),
        f"Driver suspend flow: {spread(stats['suspend_flow_s'])}; resume flow: {spread(stats['resume_flow_s'])}.",
        "Wake reasons: " + (", ".join(f"{k} ×{v}" for k, v in stats["wake_reasons"].items()) or "none logged") + ".",
        f"OS commands received: {stats['os_commands_total']} ({stats['os_commands_distinct']} kinds). Most frequent:",
    ]
    if capture_gaps:
        lines.insert(3, "No capture covers " + "; ".join(f"{g['from']} to {g['to'][11:]}" for g in capture_gaps)
                     + ": whether the device slept or was awake there is not known, so no D3 stay, flow "
                       "time or command interval above is measured across it.")
    lines += [f"  - {c['command']}: {c['count']}×"
              + (f" in {c['bursts']} bursts" if c["bursts"] != c["count"] else "")
              + f", {c['first']} to {c['last']}"
              + (f", median {c['median_interval_s']} s between bursts" if c["median_interval_s"] is not None else "")
              for c in stats["top_os_commands"]]
    if stats["failed_completions"]:
        lines.append("Completions with a non-zero status: "
                     + ", ".join(f"{k} ×{v}" for k, v in stats["failed_completions"].items()) + ".")
    if stats["roam_reasons"]:
        lines.append("Roam reasons: " + ", ".join(f"{k} ×{v}" for k, v in stats["roam_reasons"].items()) + ".")
    if stats["scan_triggers"]:
        lines.append("TASK_SCAN by ScanTrigger: " + ", ".join(f"{k} ×{v}" for k, v in stats["scan_triggers"].items()) + ".")
    return "\n".join(lines)
