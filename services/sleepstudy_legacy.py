"""
Read the older Sleep Study HTML report into the same shape as the current
report's embedded LocalSprData, so the rest of the analysis reads either.

Windows 10 up to about 20H2 (builds 14393 to 19041) rendered the report as
static tables: there is no data object in the page, only what a person sees.
Its title is "Sleep Study" (2016) or "System Power Report" (2017 on). What the
page shows is carried over:

    Static page                               LocalSprData
    summary table row (#, START TIME, ...)    one ScenarioInstance
    STATE "Screen Off" / "Sleep"              Type 1 / 2
    STATE "Modern Standby", or no STATE
      column at all (2016: every row is a
      Connected Standby session)              Type 2
    START TIME + DURATION                     EntryTimestampLocal / ExitTimestampLocal, Duration (us)
    "Charge" / "Drain"                        OnAc true / false
    "SW: 94%" / "HW: 94%"                     Metadata Info.SwLowPowerStateTime / Info.HwLowPowerStateTime
    row colour (row-low / -moderate / -high)  ActivityLevel 1 / 2 / 3
    session detail tables                     Metadata Values, under the page's own labels
    Top Offenders table                       TopBlockers
    "Activators", "Fx Devices", ... sections  BlockerGroups ("FX Devices", as the current report spells it)

Three things the page does not hold, and a reader of the result should know:

  - UTC. Every time is the test machine's local time and the page records no
    offset, so there is no EntryTimestamp and no ReportInformation UtcOffset.
  - Fractions. The low power state time is shown as a whole percent, so the
    DRIPS figures computed from it are exact to the percent, not the tick.
  - The power source, as one field. It is taken from the session's "Detailed
    OS State Data" (PowerStateAc) where the page has it, else from the energy
    column ("Charge" / "Drain"), else from the drain graph (dotted for AC,
    solid for battery). A session none of them settles is taken to be on AC,
    i.e. it is not flagged as a drain.

Standard library only.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from html.parser import HTMLParser

SOURCE_FORMAT = "html_static"
_TITLES = ("sleep study", "system power report")
_ANCHOR = "connected-standby-session-"
_STATE_TYPES = {"screen off": 1, "sleep": 2, "modern standby": 2, "connected standby": 2}
_LEVELS = {"info": 0, "neutral": 0, "low": 1, "moderate": 2, "high": 3}
_GROUP_NAMES = {"fx devices": "FX Devices", "soc subsystems": "SOC Subsystems"}
_OS_STATE_GROUP = "Detailed OS State Data"
_VOID = {"col", "input", "br", "hr", "img", "meta", "link"}
_SEC_TO_100NS = 10_000_000
# The drain graph's line types: 1-4 are drawn solid (battery), 5-8 dotted (AC);
# within each, the colour runs neutral, low, moderate, high.
_GRAPH_ENTRY = re.compile(r'x0:\s*"([^"]+)"[^}]*?type:\s*(\d+)')


def is_legacy_report_text(text: str) -> bool:
    """True for the static Sleep Study page (and not the current one)."""
    if "LocalSprData" in text:
        return False
    m = re.search(r"<title>\s*(.*?)\s*</title>", text, re.IGNORECASE | re.DOTALL)
    return bool(m) and m.group(1).strip().lower() in _TITLES and _ANCHOR in text


def is_legacy_report(path: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
            return is_legacy_report_text(fh.read())
    except OSError:
        return False


# ── A small tree of the page ───────────────────────────────────────────────────

class _Node:
    __slots__ = ("tag", "attrs", "kids", "parent")

    def __init__(self, tag, attrs, parent=None):
        self.tag, self.attrs, self.kids, self.parent = tag, attrs, [], parent

    def classes(self) -> list:
        return (self.attrs.get("class") or "").split()

    def text(self) -> str:
        parts, stack = [], [self]
        while stack:
            node = stack.pop()
            if isinstance(node, str):
                parts.append(node)
            else:
                stack.extend(reversed(node.kids))
        return " ".join("".join(parts).split())

    def walk(self, stop=None):
        """Every element under this one, in page order; `stop(node)` true
        yields the node but does not go inside it."""
        stack = [k for k in reversed(self.kids) if not isinstance(k, str)]
        while stack:
            node = stack.pop()
            yield node
            if stop is None or not stop(node):
                stack.extend(k for k in reversed(node.kids) if not isinstance(k, str))

    def find(self, tag=None, cls=None, stop=None) -> list:
        return [n for n in self.walk(stop) if (tag is None or n.tag == tag)
                and (cls is None or cls in n.classes())]

    def children(self, tag=None) -> list:
        return [k for k in self.kids if not isinstance(k, str) and (tag is None or k.tag == tag)]


class _Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = self.cur = _Node("root", {})

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, dict(attrs), self.cur)
        self.cur.kids.append(node)
        if tag not in _VOID:
            self.cur = node

    def handle_startendtag(self, tag, attrs):
        self.cur.kids.append(_Node(tag, dict(attrs), self.cur))

    def handle_endtag(self, tag):
        node = self.cur
        while node is not None and node.tag != tag:
            node = node.parent
        if node is not None and node.parent is not None:
            self.cur = node.parent

    def handle_data(self, data):
        if self.cur.tag not in ("script", "style"):
            self.cur.kids.append(data)


# ── Cells ──────────────────────────────────────────────────────────────────────

def _hms(text: str):
    """'0:19:02', '11:47:04' or '1.02:03:04' (days first) as seconds, else None."""
    m = re.fullmatch(r"\s*(?:(\d+)\.)?(\d+):(\d{2}):(\d{2})\s*", text or "")
    if not m:
        return None
    days, hours, minutes, seconds = (int(g or 0) for g in m.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def _percent(text: str):
    """'SW: 94%', ' HW: 0% ' or '96%' as a number; '-' is None."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", text or "")
    return float(m.group(1)) if m else None


def _number(text: str):
    """'51690 mWh', '3,452 mWh' as an int, else None."""
    m = re.search(r"-?\d[\d,]*", text or "")
    return int(m.group(0).replace(",", "")) if m else None


def _reason(text: str) -> str:
    """'11 (Screen Off Request)' -> 'Screen Off Request'."""
    m = re.search(r"\(([^)]*)\)", text or "")
    return m.group(1) if m else (text or "")


def _stamp(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _level(classes, prefix: str) -> int:
    for c in classes:
        if c.startswith(prefix) and c[len(prefix):] in _LEVELS:    # not "analysis-container"
            return _LEVELS[c[len(prefix):]]
    return 0


def _pairs(table: _Node) -> list:
    """A table as Key / Value pairs. A label cell followed by a value cell is
    that pair. Under a row of labels, a value row is read column by column
    (the "% ACTIVE TIME | ACTIVE TIME" tables); under column headings, each
    row is keyed by its first cell (wake sources, per-app counters)."""
    out, header, by_row = [], None, False
    for thead in table.children("thead"):
        heads = [th.text() for th in thead.find("th")]
        if len(heads) > 1:
            header, by_row = heads, True
    for tr in table.find("tr"):
        cells = [c for c in tr.kids if not isinstance(c, str) and c.tag in ("td", "th")]
        if not cells or (tr.parent is not None and tr.parent.tag == "thead"):
            continue
        texts = [c.text() for c in cells]
        ths = [c for c in cells if c.tag == "th"]
        labels = [c for c in cells if {"label", "labeldetails"} & set(c.classes())]
        if len(cells) > 1 and len(ths) == len(cells):
            header, by_row = texts, True
        elif len(cells) > 1 and len(labels) == len(cells):
            header, by_row = texts, False
        elif len(cells) == 1:                       # a caption
            out.append({"Key": texts[0], "Value": ""})
        elif len(cells) == 2 and (labels or ths):
            out.append({"Key": texts[0], "Value": texts[1]})
        elif header and len(header) == len(cells) and not by_row:
            out += [{"Key": k, "Value": v} for k, v in zip(header, texts)]
        elif header and len(header) == len(cells) == 2:
            out.append({"Key": texts[0], "Value": texts[1]})
        elif header and len(header) == len(cells):
            out.append({"Key": texts[0],
                        "Value": ", ".join(f"{k}={v}" for k, v in zip(header[1:], texts[1:]))})
        else:
            out.append({"Key": texts[0], "Value": ", ".join(texts[1:])})
    return out


def _is_container(node) -> bool:
    return node.tag == "div" and "analysis-container" in node.classes()


def _blocker(div: _Node) -> dict:
    """An "analysis-container" block: its heading, its own tables, and the
    blocks nested in it."""
    heads = div.children("h1")
    name = re.sub(r"^\+\s*", "", heads[0].text()) if heads else ""
    values, children = [], []
    for node in div.walk(stop=_is_container):
        if _is_container(node):
            children.append(_blocker(node))
        elif node.tag == "table":
            values += _pairs(node)
    seconds = next((_hms(v["Value"]) for v in values if v["Key"] == "ACTIVE TIME"), None)
    percent = next((_percent(v["Value"]) for v in values if v["Key"] == "% ACTIVE TIME"), None)
    return {"Name": name, "ActiveTime": (seconds or 0) * _SEC_TO_100NS,
            "ActiveTimePercent": percent or 0.0,
            "ActivityLevel": _level(div.classes(), "analysis-"),
            "Metadata": {"FriendlyName": "Detailed Blocker Information", "Values": values},
            "Children": children}


def _top_blockers(table: _Node, session_id: int) -> list:
    out = []
    for tr in table.find("tr"):
        cells = tr.children("td")
        if len(cells) < 4:
            continue
        out.append({"Name": cells[0].text(), "Type": cells[1].text(),
                    "ActiveTimePercent": _percent(cells[2].text()) or 0.0,
                    "ActiveTime": (_hms(cells[3].text()) or 0) * _SEC_TO_100NS,
                    "ActivityLevel": _level(tr.classes(), "row-"), "ScenarioId": session_id})
    return out


# ── Sessions ───────────────────────────────────────────────────────────────────

def _summary_rows(table: _Node) -> list:
    """The summary table, one dict per session row."""
    rows, day = [], None
    for tr in table.find("tr"):
        link = tr.find("a", "row-link")
        if not link:
            continue
        cell = {}
        for td in tr.children("td"):
            for c in td.classes():
                cell.setdefault(c, []).append(td)
        date = " ".join(s.text() for s in tr.find("span", "date")).strip()
        clock = " ".join(s.text() for s in tr.find("span", "time")).strip()
        if date:
            day = date
        try:
            start = datetime.strptime(f"{day} {clock}", "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            start = None
        low = [td.text() for td in cell.get("percentLowPowerStateTime", [])]
        hw = next((t for t in low if "HW" in t.upper()), None)
        sw = next((t for t in low if "HW" not in t.upper()), None)
        mw = [td.text() for td in cell.get("mw", [])]
        rows.append({
            "id": _number(link[0].text()),
            "start": start,
            "seconds": _hms(cell["hms"][0].text()) if cell.get("hms") else None,
            "state": cell["state"][0].text() if cell.get("state") else None,
            "charge": (cell["chargeOrDrain"][0].text() if cell.get("chargeOrDrain") else "").lower(),
            "sw": _percent(sw), "hw": _percent(hw),
            "energy_mwh": next((_number(t) for t in mw if "mWh" in t), None),
            "level": _level(tr.classes(), "row-"),
        })
    return rows


def _graph_power(text: str) -> dict:
    """{start time: on AC} from the drain graph's data."""
    out = {}
    block = text.find("drainGraphData")
    if block < 0:
        return out
    end = text.find("];", block)
    for m in _GRAPH_ENTRY.finditer(text, block, end if end >= 0 else len(text)):
        out.setdefault(m.group(1)[:19], int(m.group(2)) >= 5)
    return out


def _sections(body: _Node) -> dict:
    """{session id: the elements between its anchor and the next one}."""
    out = {}
    for a in body.find("a"):
        name = a.attrs.get("name") or ""
        if not name.startswith(_ANCHOR) or a.parent is None:
            continue
        try:
            sid = int(name[len(_ANCHOR):])
        except ValueError:
            continue
        nodes, seen = [], False
        for k in a.parent.kids:
            if k is a:
                seen = True
            elif seen and not isinstance(k, str):
                if k.tag == "a" and (k.attrs.get("name") or "").startswith(_ANCHOR):
                    break
                nodes.append(k)
        out[sid] = nodes
    return out


_DETAIL_KEYS = {
    "CS ENTER REASON": "Info.EnterReason", "CS EXIT REASON": "Info.ExitReason",
    "REMAINING CHARGE CAPACITY AT ENTRY": "Battery.EntryRemainingCapacity",
    "FULL CHARGE CAPACITY AT ENTRY": "Battery.EntryFullChargeCapacity",
    "REMAINING CHARGE CAPACITY AT EXIT": "Battery.ExitRemainingCapacity",
    "FULL CHARGE CAPACITY AT EXIT": "Battery.ExitFullChargeCapacity",
    "PEP PRE-VETO COUNT": "Info.PreVetoCount",
    "DIRECTED DRIPS TRANSITIONS": "Info.DirectedDripsTransitionCount",
}


def _session(row: dict, nodes: list, graph: dict) -> dict:
    seconds = row["seconds"] or 0
    state = row["state"]
    # The 2016 page has no STATE column: it lists Connected Standby sessions only.
    stype = 2 if state is None else _STATE_TYPES.get(state.lower(), 0)
    if row["charge"].startswith("drain"):
        on_ac = False
    elif row["charge"].startswith("charge"):
        on_ac = True
    else:
        on_ac = graph.get(row["start"].strftime("%Y-%m-%dT%H:%M:%S"), True) if row["start"] else True
    s = {
        "Type": stype,
        "TypeName": state or "Connected Standby",
        "SessionId": row["id"],
        "ActivityLevel": row["level"],
        "Duration": seconds * 1_000_000,
        "OnAc": on_ac,
        "TopBlockers": None,
        "BlockerGroups": [],
    }
    if row["start"] is not None:
        s["EntryTimestampLocal"] = _stamp(row["start"])
        s["ExitTimestampLocal"] = _stamp(row["start"] + timedelta(seconds=seconds))
    values = []
    for key, pct in (("Info.SwLowPowerStateTime", row["sw"]), ("Info.HwLowPowerStateTime", row["hw"])):
        if pct is not None:
            values.append({"Key": key, "Value": int(round(pct / 100 * seconds * _SEC_TO_100NS))})
    top, groups = [], []
    for node in nodes:
        scope = [node] if _is_container(node) else [node] + list(node.walk(stop=_is_container))
        for n in scope:
            if _is_container(n):
                block = _blocker(n)
                name = _GROUP_NAMES.get(block["Name"].lower(), block["Name"])
                groups.append({"Name": name, "Blockers": block["Children"],
                               "ActivityLevel": block["ActivityLevel"],
                               "Metadata": {"Values": block["Metadata"]["Values"]}})
            elif n.tag == "table" and "top-blocker" in n.classes():
                top += _top_blockers(n, row["id"])
            elif n.tag == "div" and any(c.startswith("scenario-details") for c in n.classes()):
                for table in n.find("table"):
                    for pair in _pairs(table):
                        key = _DETAIL_KEYS.get(pair["Key"])
                        if key and key.startswith("Battery."):
                            number = _number(pair["Value"])
                            if number is not None:
                                values.append({"Key": key, "Value": number})
                                s[key.split(".", 1)[1]] = number
                        elif key and key.endswith("Reason"):
                            values.append({"Key": key, "Value": _reason(pair["Value"])})
                            s[key.split(".", 1)[1]] = _reason(pair["Value"])
                        elif key:
                            values.append({"Key": key, "Value": pair["Value"]})
                        values.append(pair)
    # The OS's own record of the session, where the page has it, states the
    # power source outright; it outranks what the energy column implies.
    for group in groups:
        if group["Name"] == _OS_STATE_GROUP:
            recorded = next((v["Value"] for v in group["Metadata"]["Values"]
                             if v["Key"] == "PowerStateAc"), None)
            if recorded in ("0", "1"):
                s["OnAc"] = recorded == "1"
    s["Metadata"] = {"FriendlyName": "Detailed Session Information", "Values": values}
    s["TopBlockers"] = top or None
    s["BlockerGroups"] = groups
    return s


def parse_legacy_report(text: str) -> dict:
    """The static report as a LocalSprData-shaped dict. Raises ValueError for
    a page with no session table."""
    start = text.find("<body")
    tree = _Tree()
    tree.feed(text[start if start >= 0 else 0:])
    tree.close()
    body = tree.root
    table = next((t for t in body.find("table") if t.attrs.get("id") == "summary-table"), None)
    if table is None:
        raise ValueError("not a Sleep Study report this tool can read (no session table in the page)")
    rows = [r for r in _summary_rows(table) if r["id"] is not None]
    sections = _sections(body)
    graph = _graph_power(text)
    sessions = [_session(r, sections.get(r["id"], []), graph) for r in rows]

    head = {}
    for defs in body.find("table", "defs"):
        head = {p["Key"]: p["Value"] for p in _pairs(defs)}
        break
    bios = (head.get("BIOS") or "").split()
    info = {"SourceFormat": SOURCE_FORMAT, "UtcOffset": None,
            "ReportTime": head.get("REPORT TIME", "")}
    system = {"ComputerName": head.get("COMPUTER NAME", ""),
              "SystemProductName": head.get("SYSTEM PRODUCT NAME", ""),
              "BIOSVersion": bios[0] if bios else "",
              "BIOSDate": bios[1] if len(bios) > 1 else "",
              "OSBuild": head.get("OS BUILD", ""),
              "PlatformRole": head.get("PLATFORM ROLE", "")}
    return {"ReportInformation": info, "SystemInformation": system, "Batteries": [],
            "ScenarioInstances": sessions}
