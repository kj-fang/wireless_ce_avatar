"""
Converter: CE "Wi-Fi SW Issue Debugging Checklist" xlsx -> committed JSON.

Stdlib-only (zipfile + ElementTree) so neither the converter nor the app
needs openpyxl. Run whenever the team revs the checklist, commit the diff:

    python -m services.handsfree.checklist_convert "<path to checklist.xlsx>" \
        [--radio wifi|bt] [-o <out.json>]

--radio bt writes checklist_data/bt_debug_checklist.json from the
"Intel_Windows_Bluetooth_SW_Issue_Debugging_Checklist" workbook and skips
the Wi-Fi-only item policy (_apply_item_policy).

The xlsx itself is NOT committed; services/handsfree/checklist_data/debug_checklist.json
is the runtime source of truth (see services/handsfree/checklist.py).

Sheet structure (verified against Rev1_0):
  * Main tab: "Step1" block rows = general-info questions (col B, example in
    col D); "Step2" block rows = domain name (col B) + description (col C);
    "Step3" block rows = log-capture rules (col B) -> "capture_rules".
  * BT only: "Log Reference" tab (Log | Capture Tool | When / Notes | Used in
    Tab(s)) -> "log_reference", rendered into BT request_logs drafts.
  * One tab per domain: sections delimited by col-A cells exactly equal to
    "Required Log" / "Required Info" / "Initial Triage"; items in col A with
    example hints in col C. "Check Items" header rows are skipped; preamble
    lines before the first section land in the domain's "notes".
  * Connectivity / P2P / OEM Tools use a sub-category TABLE per section
    instead (see _parse_domain) — the header row tells which columns hold
    the items and the example hints.
"""

from __future__ import annotations

import argparse
import json
import posixpath
import re
import sys
import zipfile
from pathlib import Path
from typing import Optional
from xml.etree import ElementTree as ET

_M = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

_SECTION_NAMES = {"required log": "required_log",
                  "required info": "required_info",
                  "initial triage": "initial_triage"}
# Tabs that are not issue domains.
_NON_DOMAIN_SHEETS = {"revisions", "main", "sheet1"}


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def _load_sheets(path: str) -> list[tuple[str, list[dict]]]:
    """[(sheet_name, rows)] where each row is {col_letter: text}."""
    z = zipfile.ZipFile(path)
    try:
        sst = ["".join(t.text or "" for t in si.iter(_M + "t"))
               for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(_M + "si")]
    except KeyError:
        sst = []
    wb = ET.fromstring(z.read("xl/workbook.xml"))
    rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
    relmap = {r.get("Id"): r.get("Target") for r in rels}

    out = []
    for s in wb.find(_M + "sheets"):
        # Targets are relative to xl/ unless package-absolute ("/xl/...").
        target = relmap[s.get(_R + "id")]
        member = (target.lstrip("/") if target.startswith("/")
                  else posixpath.normpath(posixpath.join("xl", target)))
        ws = ET.fromstring(z.read(member))
        rows = []
        for row in ws.iter(_M + "row"):
            cells: dict = {}
            for c in row.iter(_M + "c"):
                t = c.get("t")
                v = c.find(_M + "v")
                if t == "s" and v is not None:
                    val = sst[int(v.text)]
                elif t == "inlineStr":
                    val = "".join(x.text or "" for x in c.iter(_M + "t"))
                else:
                    val = v.text if v is not None else ""
                val = _norm_ws(val)
                if val:
                    cells[re.match(r"[A-Z]+", c.get("r")).group(0)] = val
            if cells:
                rows.append(cells)
        out.append((s.get("name"), rows))
    return out


def _parse_main(rows: list[dict]) -> tuple[list[dict], dict, list[str]]:
    """-> (general_info items, {domain_name: description}, Step-3 capture rules)."""
    general: list[dict] = []
    domains: dict = {}
    rules: list[str] = []
    block = None
    for r in rows:
        a = r.get("A", "")
        if a.lower().startswith("step1"):
            block = "general"
            continue
        if a.lower().startswith("step2"):
            block = "domains"
            continue
        if a.lower().startswith("step3"):
            block = "rules"
            continue
        b = r.get("B", "")
        if block == "rules":
            # B = one rule ("General Rules" is the block title); a rule with no B
            # sits in A (BT: "General Good Practice 1) ...").
            rule = b or a
            if rule and rule.lower() != "general rules":
                rules.append(rule)
            continue
        if not b or b.lower() == "check items":
            continue
        if block == "general":
            general.append({"item": b, "example": r.get("D", "")})
        elif block == "domains":
            domains[b] = r.get("C", "")
    return general, domains, rules


def _parse_log_reference(rows: list[dict]) -> list[dict]:
    """BT 'Log Reference' tab: Log | Capture Tool | When / Notes | Used in Tab(s).
    tabs ["*"] = any domain; "(optional)" / "(on request)" become flags."""
    out: list[dict] = []
    for r in rows:
        log, tabs = r.get("A", ""), r.get("D", "")
        if not log or not tabs or log.lower() == "log":
            continue
        low = tabs.lower()
        names = re.sub(r"\((optional|on request)\)", "", tabs, flags=re.I)
        names = [t.strip() for t in names.split(",") if t.strip()]
        out.append({"log": log, "tool": r.get("B", ""), "when": r.get("C", ""),
                    "tabs": ["*"] if names == ["Any"] else names,
                    "optional": "(optional)" in low,
                    "on_request": "(on request)" in low})
    return out


def _table_header(row: dict) -> Optional[dict]:
    """Column roles of a sub-category table header row, or None. Such a row
    has 'Check Items' in a column OTHER than A (col A titles the sub-category
    column: 'Issue Type' / 'Tool'); flat sections title col A itself."""
    item_col = next((col for col, v in row.items()
                     if col != "A" and v.lower() == "check items"), None)
    if not item_col:
        return None
    return {"item": item_col,
            "desc": next((col for col, v in row.items()
                          if v.lower() == "description"), None),
            "example": next((col for col, v in row.items()
                             if "example" in v.lower()), None)}


def _parse_domain(rows: list[dict]) -> dict:
    """Two section layouts exist:

    * FLAT (most tabs): items in col A, example hint in col C.
    * SUB-CATEGORY TABLE, columns read off the header row:
        Connectivity, P2P: 'Issue Type | Description | Check Items | ... |
                           ... Example'  (items in C, hints in E)
        OEM Tools:         'Issue Type|Tool | Check Items | ... | ... Example'
                           (items in B, hints in D, no description)
      A row with col A starts a sub-category (name=A); rows without col A
      continue the current sub-category's items.
    """
    d = {"required_log": [], "required_info": [], "initial_triage": [],
         "notes": [], "subcategories": {}}
    section = None
    cols: Optional[dict] = None              # set => sub-category table
    cur_subcat = ""
    flat_example_col = "C"
    for r in rows:
        a = r.get("A", "")
        if a.startswith("<<"):              # "<< Back to Main" navigation link
            continue
        key = _SECTION_NAMES.get(a.lower()) if a else None
        if key:
            section, cols, cur_subcat, flat_example_col = key, None, "", "C"
            continue
        if a.lower() == "check items":
            # BT tabs put a "Customer Feedback" column in C, pushing the hint to D.
            flat_example_col = next((col for col, v in r.items()
                                     if "example" in v.lower()), "C")
            continue
        header = _table_header(r)
        if header:
            cols = header
            continue
        if section is None:
            if a:
                d["notes"].append(a)
            continue
        if cols:
            if a.lower().startswith("note:"):
                d[section].append({"item": a, "example": "", "subcat": cur_subcat})
                continue
            if a:                            # new sub-category
                desc = r.get(cols["desc"], "") if cols["desc"] else ""
                name = a
                # Same name, different description (BT PLDR: Core vs Product
                # Reset) would merge two item lists — keep them apart.
                if desc and d["subcategories"].get(name, desc) != desc:
                    name = f"{a} ({desc})"
                cur_subcat = name
                d["subcategories"].setdefault(name, desc)
            item = r.get(cols["item"], "")
            if item:
                d[section].append({
                    "item": item,
                    "example": r.get(cols["example"], "") if cols["example"] else "",
                    "subcat": cur_subcat})
        elif a:
            d[section].append({"item": a, "example": r.get(flat_example_col, "")})
    for k in ("notes", "subcategories"):
        if not d[k]:
            del d[k]
    return d


# CE-team decision (2026-09-30): Air sniffer log and OS log are NOT requested
# from customers — except for performance debugging, where they matter
# (P2P's Performance sub-category and the Performance domain tab keep them).
# Applied at convert time so re-running against a new checklist revision
# preserves the policy. Initial-triage guidance notes are never touched.
_DROP_ITEM_RE = re.compile(r"(?i)^(\d+\)\s*)?(air sniffer log|os log)\b")


def _apply_item_policy(data: dict) -> dict:
    for dom_name, dom in data["domains"].items():
        if dom_name == "Performance":
            continue
        for sec in ("required_log", "required_info"):
            dom[sec] = [e for e in dom.get(sec, [])
                        if e.get("subcat") == "Performance"
                        or not _DROP_ITEM_RE.match(e["item"])]
    return data


def convert(xlsx_path: str, radio: str = "wifi") -> dict:
    sheets = _load_sheets(xlsx_path)
    by_name = {name: rows for name, rows in sheets}
    if "Main" not in by_name:
        raise SystemExit("no 'Main' sheet — is this the debugging checklist?")
    general, domain_desc, capture_rules = _parse_main(by_name["Main"])

    revision = ""
    m = re.search(r"Rev(\d+)[_\.p](\d+)", Path(xlsx_path).name)
    if m:
        revision = f"Rev{m.group(1)}_{m.group(2)}"

    domains: dict = {}
    for name, rows in sheets:
        if name.lower() in _NON_DOMAIN_SHEETS:
            continue
        parsed = _parse_domain(rows)
        if not any(parsed.get(k) for k in _SECTION_NAMES.values()):
            continue    # a stray empty tab
        # Main's Step-2 key may differ slightly from the tab name
        # (e.g. tab "WowLAN" vs Step-2 "Wowlan") — match case-insensitively.
        desc = next((v for k, v in domain_desc.items()
                     if k.lower() == name.lower()), "")
        parsed["description"] = desc
        domains[name] = parsed

    data = {"revision": revision,
            "generated_from": Path(xlsx_path).name,
            "general_info": general,
            "domains": domains}
    # Customer log-capture guidance for request_logs drafts (BT workbook only so far).
    if "Log Reference" in by_name:
        data["log_reference"] = _parse_log_reference(by_name["Log Reference"])
        data["capture_rules"] = capture_rules
    # The sniffer / OS-log policy is a Wi-Fi CE decision; the BT checklist
    # already marks its sniffer and MSFT-tracing items optional.
    return _apply_item_policy(data) if radio == "wifi" else data


_DEFAULT_OUT = {"wifi": "debug_checklist.json", "bt": "bt_debug_checklist.json"}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("xlsx")
    ap.add_argument("--radio", choices=sorted(_DEFAULT_OUT), default="wifi")
    ap.add_argument("-o", "--out", default=None,
                    help="default: checklist_data/debug_checklist.json (wifi) or "
                         "checklist_data/bt_debug_checklist.json (bt)")
    args = ap.parse_args(argv)
    data = convert(args.xlsx, radio=args.radio)
    out = Path(args.out or Path(__file__).parent / "checklist_data" / _DEFAULT_OUT[args.radio])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                   encoding="utf-8")
    print(f"wrote {out}  (domains: {len(data['domains'])}, "
          f"general_info: {len(data['general_info'])}, rev: {data['revision']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
