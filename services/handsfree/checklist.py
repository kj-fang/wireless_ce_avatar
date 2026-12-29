"""
Issue-type debug checklist: load, domain resolution, pre-fill, rendering.

Backed by services/handsfree/checklist_data/debug_checklist.json (generated from the CE
team's "Wi-Fi SW Issue Debugging Checklist" xlsx by checklist_convert.py).

Used for the customer-facing FIRST RESPONSE on every case: the identified
domain's Required Log / Required Info items are rendered as a checklist,
pre-filled ([x] + value) for whatever the customer already provided —
deterministic pipeline facts first, one LLM pass for the free-text rest —
and the domain's Initial Triage items become "please verify" steps.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Callable, Optional

_DATA_DIR = Path(__file__).parent / "checklist_data"
_DATA_PATHS = {"wifi": _DATA_DIR / "debug_checklist.json",
               "bt": _DATA_DIR / "bt_debug_checklist.json"}
_cache: dict = {}

FALLBACK_DOMAIN = "Others"

# classification/issue_type wordings seen in the app -> checklist tab names.
_DOMAIN_ALIASES = {
    "yb": "Yellow Bang",
    "yb/lost": "Yellow Bang",
    "yellow bang (yb)": "Yellow Bang",
    "device lost": "Yellow Bang",
    "wowlan": "WowLAN",
    "wake on wlan": "WowLAN",
    "p2p": "P2P (Miracast)",
    "miracast": "P2P (Miracast)",
    "throughput": "Performance",
    "power consumption": "Power Consumption (MS)",
    "sleepstudy": "Power Consumption (MS)",
    "hang": "System Hang",
}

# Same role for the Bluetooth checklist tabs.
_BT_DOMAIN_ALIASES = {
    "a2dp": "Audio",
    "hfp": "Audio",
    "le audio": "Audio",
    "headset": "Audio",
    "speaker": "Audio",
    "no sound": "Audio",
    "choppy": "Audio",
    "stutter": "Audio",
    "coexistence": "Coex",
    "connectivity": "Connection",
    "pairing": "Connection",
    "disconnect": "Connection",
    "reconnect": "Connection",
    "core reset": "PLDR",
    "product reset": "PLDR",
    "blue screen": "BSOD",
    # "Yellow Bang" tab added in BT checklist Rev0p3.
    "yb": "Yellow Bang",
    "yb/lost": "Yellow Bang",
    "device lost": "Yellow Bang",
    "yellow mark": "Yellow Bang",
}


def _radio(radio: Optional[str]) -> str:
    """'bt' for a Bluetooth case, else 'wifi' (BSOD / unknown keep Wi-Fi)."""
    return "bt" if str(radio or "").strip().lower() == "bt" else "wifi"


def load_checklist(radio: Optional[str] = "wifi") -> dict:
    key = _radio(radio)
    if key not in _cache:
        _cache[key] = json.loads(_DATA_PATHS[key].read_text(encoding="utf-8"))
    return _cache[key]


def domain_names(radio: Optional[str] = "wifi") -> list[str]:
    return list(load_checklist(radio)["domains"].keys())


def resolve_domain(name: str, radio: Optional[str] = "wifi") -> str:
    """Map a free-form issue type / domain wording onto a checklist tab name.
    Unknown or empty -> FALLBACK_DOMAIN."""
    raw = re.sub(r"\s+", " ", str(name or "")).strip()
    if not raw:
        return FALLBACK_DOMAIN
    low = raw.lower()
    domains = load_checklist(radio)["domains"]
    aliases = _BT_DOMAIN_ALIASES if _radio(radio) == "bt" else _DOMAIN_ALIASES
    for d in domains:
        if d.lower() == low:
            return d
    if low in aliases:
        return aliases[low]
    # substring match either way ("Connectivity issue" -> Connectivity)
    for d in domains:
        if d.lower() in low or low in d.lower():
            return d
    for alias, d in aliases.items():
        # "yb" sits inside ordinary words (keyboard, playback).
        if (re.search(r"\byb\b", low) if alias == "yb" else alias in low):
            return d
    return FALLBACK_DOMAIN


def domain_subcategories(domain: str, radio: Optional[str] = "wifi") -> dict:
    """{name: description} for the domain's sub-categories ({} when flat)."""
    dom = load_checklist(radio)["domains"].get(domain) or {}
    return dict(dom.get("subcategories") or {})


# Domains whose sub-categories are peers with no sensible default (value =
# the noun used in the ask). When the case names none of them the reply
# ASKS which one applies instead of guessing — a wrong guess would request
# another tool's logs.
_SUBCAT_ASK = {"OEM Tools": "OEM tool"}


def resolve_subcategory(domain: str, name: str = "", context_text: str = "",
                        radio: Optional[str] = "wifi") -> str:
    """Pick the applicable sub-category for a domain (e.g. Connectivity ->
    Connectivity/Scan/Roaming). Order: explicit name match -> keyword hit in
    the case text -> the sub-category named like the domain -> first one.
    Returns "" for domains without sub-categories, and for _SUBCAT_ASK
    domains when nothing matched (the reply then asks which one)."""
    return resolve_subcategory_explained(domain, name, context_text, radio)[0]


def resolve_subcategory_explained(domain: str, name: str = "",
                                  context_text: str = "",
                                  radio: Optional[str] = "wifi") -> tuple:
    """resolve_subcategory plus HOW it decided (the live panel shows it):
    (sub, rule), rule one of "none" (domain has no sub-categories),
    "explicit" (the reader / IPS named it), "keyword:<word>" (found in the
    case text), "named_like_domain", "ask" (OEM Tools: nothing matched, the
    reply asks which tool), "first" (default)."""
    subs = domain_subcategories(domain, radio)
    if not subs:
        return "", "none"

    def _word(sub: str, text: str) -> bool:
        return bool(re.search(rf"\b{re.escape(sub.lower())}\b", text))

    raw = re.sub(r"\s+", " ", str(name or "")).strip().lower()
    for sub in subs:
        if not raw:
            break
        # Acronym sub-categories (OEM tools: ANT, DRTU, ...) match as whole
        # words only — "ant" must not hit "constant" / "antenna".
        if sub.isupper():
            if _word(sub, raw):
                return sub, "explicit"
        elif sub.lower() == raw or sub.lower() in raw or raw in sub.lower():
            return sub, "explicit"
    text = str(context_text or "").lower()
    if text:
        # most-specific keyword first (e.g. "roam"/"scan" beat generic connect)
        for sub in subs:
            if sub.lower() == domain.lower():
                continue
            if sub.isupper():
                if _word(sub, text):
                    return sub, f"keyword:{sub}"
                continue
            root = sub.lower().rstrip("gmi")[:4] if len(sub) > 4 else sub.lower()
            if root and root in text:
                return sub, f"keyword:{root}"
    for sub in subs:
        if sub.lower() == domain.lower():
            return sub, "named_like_domain"
    if domain in _SUBCAT_ASK:
        return "", "ask"
    return next(iter(subs)), "first"


def subcategory_ask(domain: str, subcat: str, radio: Optional[str] = "wifi") -> str:
    """The 'which one?' question for a _SUBCAT_ASK domain whose sub-category
    could not be identified; "" otherwise."""
    if subcat or domain not in _SUBCAT_ASK:
        return ""
    names = " / ".join(domain_subcategories(domain, radio))
    noun = _SUBCAT_ASK[domain]
    return (f"Which {noun} is the issue with ({names})? — please provide "
            f"(the required logs and verification steps differ per {noun})")


def _entry_in_subcat(entry: dict, subcat: str) -> bool:
    return entry.get("subcat") in (None, "", subcat)


# archive_contents key -> the Log Reference entry it already satisfies.
_HAVE_LOG = {"hlk": "hlk log"}


def capture_guide_lines(domain: str, radio: Optional[str] = "wifi",
                        have: Optional[dict] = None) -> list[str]:
    """Customer-facing 'which logs, which tool' + capture rules for a
    request_logs draft, from the checklist's Log Reference / Step-3 rules.
    `have` = analysis.archive_contents: logs already attached are not asked
    for again. [] when the checklist has no Log Reference (Wi-Fi today)."""
    data = load_checklist(radio)
    refs = data.get("log_reference") or []
    if not refs:
        return []
    domain = resolve_domain(domain, radio)
    attached = {_HAVE_LOG[k] for k, n in (have or {}).items() if n and k in _HAVE_LOG}
    # Logs Intel asks for only later (e.g. Gacrux) stay out of a first request.
    picked = [r for r in refs if not r.get("on_request")
              and (domain in r.get("tabs", []) or "*" in r.get("tabs", []))]
    lines: list[str] = []
    if picked:
        lines.append(f"Logs to collect for this {domain} issue:")
    for r in picked:
        if r["log"].lower() in attached:
            lines.append(f"  - {r['log']} — already in the attached archive, "
                         "no need to send it again.")
            continue
        tool = f" — capture tool: {r['tool']}" if r.get("tool") else ""
        opt = " (optional)" if r.get("optional") else ""
        lines.append(f"  - {r['log']}{opt}{tool}. {r.get('when', '')}".rstrip())
    rules = data.get("capture_rules") or []
    if rules:
        lines += ["", "Log capture rules:"] + [f"  - {x}" for x in rules]
    return lines


# ---------------------------------------------------------------------------
# Pre-fill
# ---------------------------------------------------------------------------

def _blank_fills(domain: str, subcat: str = "", radio: Optional[str] = "wifi") -> dict:
    """{"general_info": [...], "required_log": [...], "required_info": [...]}
    where each entry is {"item", "example", "provided": False, "value": ""}.
    For sub-categorized domains only the chosen sub-category's items are
    included (entries without a subcat tag always are)."""
    data = load_checklist(radio)
    dom = data["domains"].get(domain) or data["domains"][FALLBACK_DOMAIN]
    out = {"general_info": [dict(e, provided=False, value="")
                            for e in data["general_info"]]}
    for sec in ("required_log", "required_info"):
        out[sec] = [dict(e, provided=False, value="")
                    for e in dom.get(sec, []) if _entry_in_subcat(e, subcat)]
    return out


# Form answers that mean "not provided" (same set the runner rejects).
_PLACEHOLDER_ANSWERS = {"na", "n/a", "none"}


# Why a BSOD with a crash dump is not asked for the reproduction time.
DUMP_TIME_WAIVER = "not required — the crash dump carries the crash time"
# Start of every pipeline waiver of the reproduction time (BSOD dump, HLK, registry ...).
TIME_WAIVER_PREFIX = "not required — "


def deterministic_fills(analysis, fills: dict) -> None:
    """Mark items the PIPELINE itself can vouch for. Mutates `fills`."""
    def mark(section: str, pattern: str, value: str):
        rx = re.compile(pattern, re.IGNORECASE)
        for e in fills.get(section, []):
            if rx.search(e["item"]) and not e["provided"] and value:
                e["provided"] = True
                e["value"] = value
                e["source"] = "pipeline"       # the pipeline itself vouches for it

    chosen = getattr(analysis, "chosen_attachment", "") or ""
    log_ok = bool(getattr(analysis, "log_path", "") or "")
    # mode request_logs = the pipeline itself found the logs missing or the
    # archive unreadable — never tick the item that same reply asks for.
    if chosen and getattr(analysis, "mode", "") != "request_logs":
        note = chosen + (" (WRT logs extracted)" if log_ok else " (attached)")
        mark("required_log", r"WRT Log|WPP driver log", note)
    # BSOD branch: the crash dump upload(s) the pipeline found (never when
    # the reply itself asks for the dump).
    dumps = list((getattr(analysis, "bsod", None) or {}).get("dumps") or [])
    if dumps and getattr(analysis, "log_request_reason", "") != "no_dump":
        mark("required_log", _DUMP_ITEM_RE.pattern,
             "Y (included): " + ", ".join(dumps[:4]))
        # The crash dump carries the crash time: never ask a BSOD reporter
        # for a reproduction time when the dump is there (Charles, 2026-10-14).
        # Only while the case is taken for a BSOD: a reviewer's correction to
        # another category needs the time again.
        if getattr(analysis, "bsod_case", False):
            mark("general_info", r"reproduction time|issue reproduction time",
                 DUMP_TIME_WAIVER)
    # An HLK Studio package found in the archive (runner, BT branch) is the
    # HLK log: capture_guide_lines already says it is attached, so the
    # checklist must not ask for it again.
    hlk = (getattr(analysis, "archive_contents", None) or {}).get("hlk")
    if hlk:
        mark("required_log", _HLK_ITEM_RE.pattern,
             "Y (included): " + (f"{chosen} — " if chosen else "")
             + f"{hlk} HLK test package{'s' if hlk != 1 else ''}")
    exempt = str(getattr(analysis, "issue_time_exempt", "") or "")
    if exempt:
        mark("general_info", r"reproduction time|issue reproduction time",
             TIME_WAIVER_PREFIX + exempt)
    # issue_times may be the runner's last-resort fallback to the attachment
    # upload time — that is not a customer-stated reproduction time. Domain
    # "exact time" questions (e.g. WowLAN wake-trigger time) are a different
    # fact from the failure time: left to the LLM pass.
    att_time = str(getattr(analysis, "attachment_time", "") or "")
    times = [str(t) for t in (getattr(analysis, "issue_times", None) or [])
             if str(t) != att_time]
    if times:
        mark("general_info", r"reproduction time|issue reproduction time",
             ", ".join(times[:3]))
    env = getattr(analysis, "env_detail", None) or {}
    for q, a in env.items():
        a = str(a or "").strip()
        if not a or a.lower() in _PLACEHOLDER_ANSWERS:
            continue
        if re.search(r"steps to reproduce", str(q), re.IGNORECASE):
            mark("general_info", r"reproduction steps", a[:200])
        if re.search(r"frequency", str(q), re.IGNORECASE):
            mark("general_info", r"reproduction rate", a[:100])
    # Driver check (runner._settle_driver_version): a customer on the latest
    # released branch has answered the "latest driver release" question;
    # otherwise the item stays open and the reply's driver paragraph asks.
    if getattr(analysis, "driver_check", "") == "ok":
        mark("general_info", _DRIVER_ITEM_RE.pattern,
             f"driver {getattr(analysis, 'driver_version', '')} is on the latest "
             f"released branch ({getattr(analysis, 'latest_driver', '')})")
    # Regression test (Charles, 2026-11-09): the item asks whether the issue
    # is absent on an EARLIER version and WHICH one passed, so the build
    # that introduced it can be isolated. The reproducing version alone
    # says nothing about that — only a last-known-good version the thread
    # states (reader field last_good_version) answers the item.
    last_good = str(getattr(analysis, "last_good_version", "") or "").strip()
    if last_good:
        failing = str(getattr(analysis, "driver_version", "") or "").strip()
        mark("general_info", _REGRESSION_ITEM_RE.pattern,
             f"Yes — the issue does not reproduce on driver {last_good}"
             + (f"; reproduces on {failing}" if failing else ""))


_FILL_PROMPT = """\
You are reviewing an Intel {product} support case to pre-fill a debug checklist
for the customer. For EVERY numbered item below, decide whether the case
content ALREADY answers it. Only mark provided=true when the case clearly
states the answer; copy the answer concisely (<=160 chars). Do not guess.
Customer comments are listed oldest first — a later comment supersedes the
original description.

Output ONLY valid JSON: {{"fills": {{"<number>": {{"provided": true, "value": "<answer>"}}, ...}}}}
List only the items that ARE provided.

=== CHECKLIST ITEMS ===
{items_block}

=== CASE CONTENT ===
{case_block}
"""


_WRT_ITEM_RE = re.compile(r"WRT Log|WPP driver log", re.IGNORECASE)
_DUMP_ITEM_RE = re.compile(r"Kernel Dump|memory dump|minidump|crash dump", re.IGNORECASE)
_HLK_ITEM_RE = re.compile(r"\bHLK log", re.IGNORECASE)
_DRIVER_ITEM_RE = re.compile(r"latest driver release", re.IGNORECASE)
_REGRESSION_ITEM_RE = re.compile(r"regression issue", re.IGNORECASE)
# What the reply asks for while the regression item is open (fixed text,
# posts publicly).
REGRESSION_ASK = ("the last driver version on which the issue did NOT reproduce "
                  "(regression test)")


def llm_fill(llm, fills: dict, case_material: str, *,
             lock_wrt_items: bool = False, lock_dump_items: bool = False,
             lock_driver_item: bool = False,
             lock_regression_item: bool = False,
             radio: Optional[str] = "wifi") -> str:
    """One LLM pass over the still-unfilled items. Mutates `fills`; any
    failure leaves items unfilled (the customer is simply asked again).
    Returns how the pass went: "done", "nothing_to_fill", "no_ai" (no AI
    client was given) or "failed" - the page tells a reviewer who asked for
    a rewrite when open items were not checked against the case text.
    lock_wrt_items: the pipeline established that no usable WRT/WPP log was
    provided (request_logs) — the text pass must not tick those items from
    an attachment label, or the reply would contradict itself.
    lock_dump_items: same for the BSOD dump when the reply asks for it.
    lock_driver_item: same for "replicated on the latest driver release"
    when the driver check found the customer outdated (or unknown) and the
    reply asks for validation on the latest release.
    lock_regression_item: same for "Is this a regression issue?" when no
    last-known-good version is stated — a reproducing version alone must
    not tick it; the reply asks which earlier version passed."""
    todo: list[tuple[str, dict]] = []
    for sec in ("general_info", "required_log", "required_info"):
        for e in fills.get(sec, []):
            if e["provided"]:
                continue
            if ((lock_wrt_items and _WRT_ITEM_RE.search(e["item"]))
                    or (lock_dump_items and _DUMP_ITEM_RE.search(e["item"]))
                    or (lock_driver_item and _DRIVER_ITEM_RE.search(e["item"]))
                    or (lock_regression_item and _REGRESSION_ITEM_RE.search(e["item"]))):
                e["source"] = "locked"         # the reply itself asks for it
                continue
            todo.append((sec, e))
    if not todo:
        return "nothing_to_fill"
    if llm is None:
        return "no_ai"
    items_block = "\n".join(f"{i + 1}. {e['item']}" for i, (_, e) in enumerate(todo))
    prompt = _FILL_PROMPT.format(
        product="Bluetooth" if _radio(radio) == "bt" else "Wi-Fi",
        items_block=items_block, case_block=case_material[:6000])
    try:
        from services.ace.roles import _extract_json  # noqa: F401 (heavy)
    except Exception:
        _extract_json = None
    try:
        raw = llm.chat(messages=[{"role": "user", "content": prompt}],
                       system_content="Output strict JSON only.")
        if _extract_json is not None:
            res = _extract_json(raw)
        else:
            res = json.loads(re.search(r"\{.*\}", raw, re.DOTALL).group(0))
        for num, info in (res.get("fills") or {}).items():
            try:
                idx = int(num) - 1
            except (TypeError, ValueError):
                continue
            if 0 <= idx < len(todo) and isinstance(info, dict) and info.get("provided"):
                val = str(info.get("value") or "").strip()[:160]
                if val:
                    todo[idx][1]["provided"] = True
                    todo[idx][1]["value"] = val
                    todo[idx][1]["source"] = "case text"   # read from what the customer wrote
    except Exception as e:
        print(f"[handsfree.checklist] llm fill skipped: {e}")
        return "failed"
    return "done"


def _carry_general_info(fills: dict, earlier: Optional[dict]) -> None:
    """Take over the General Info answers of an earlier fill of the SAME
    case. Those questions do not depend on the category, so a reply rewritten
    for another category keeps what was already established instead of
    asking the AI again (and possibly answering differently). The ones that
    do depend on it, the reproduction-time waivers (BSOD dump, HLK,
    registry), are not taken over."""
    known = {str(e.get("item")): e for e in ((earlier or {}).get("general_info") or [])
             if isinstance(e, dict) and e.get("provided") and e.get("value")
             and e.get("value") != DUMP_TIME_WAIVER
             and not str(e.get("value")).startswith(TIME_WAIVER_PREFIX)}
    for e in fills.get("general_info", []):
        old = known.get(str(e.get("item")))
        if old:
            e["provided"] = True
            e["value"] = old["value"]
            if old.get("source"):
                e["source"] = old["source"]


def build_fills(analysis, llm=None, general_from: Optional[dict] = None) -> dict:
    """Deterministic pipeline facts first, then one LLM pass for the rest.
    general_from: an earlier fill of this case whose General Info answers are
    kept (recategorize: the reviewer changed the category)."""
    domain = getattr(analysis, "issue_domain", "") or FALLBACK_DOMAIN
    radio = getattr(analysis, "wifi_or_bt", "")
    subcat, subcat_rule = resolve_subcategory_explained(
        domain, getattr(analysis, "issue_subcategory", ""),
        " ".join([str(getattr(analysis, "clean_description", "") or ""),
                  str(getattr(analysis, "description", "") or ""),
                  str(getattr(analysis, "subject", "") or "")]),
        radio)
    try:
        analysis.issue_subcategory = subcat
    except Exception:
        pass
    fills = _blank_fills(domain, subcat, radio)
    _carry_general_info(fills, general_from)
    deterministic_fills(analysis, fills)
    # The filled values post PUBLICLY, so the fill pass may only read what
    # the customer wrote: subject, description, the Environment Details form
    # and customer-authored comments. NOT clean_description — the reader
    # synthesizes it from ALL comments, Private-to-Intel ones included.
    history = str(getattr(analysis, "customer_history", "") or "")
    material = "\n".join(filter(None, [
        str(getattr(analysis, "subject", "") or ""),
        str(getattr(analysis, "description", "") or "")[:2500],
        "\n".join(f"{q}: {a}" for q, a in
                  (getattr(analysis, "env_detail", None) or {}).items() if a)[:1000],
        ("=== CUSTOMER COMMENTS (oldest first) ===\n" + history) if history else "",
    ]))
    ai_fill = llm_fill(
        llm, fills, material,
        lock_wrt_items=getattr(analysis, "mode", "") == "request_logs",
        lock_dump_items=getattr(analysis, "log_request_reason", "") == "no_dump",
        lock_driver_item=getattr(analysis, "driver_check", "") in ("outdated", "unknown"),
        # no passing version stated -> the text pass may not tick it
        lock_regression_item=not str(getattr(analysis, "last_good_version", "")
                                     or "").strip(),
        radio=radio)
    try:
        analysis.checklist_decision = checklist_decision(analysis, fills, domain,
                                                         subcat, subcat_rule)
        analysis.checklist_decision["ai_fill"] = ai_fill
    except Exception as e:
        print(f"[handsfree.checklist] decision record skipped: {e}")
    return fills


def checklist_decision(analysis, fills: dict, domain: str, subcat: str,
                       subcat_rule: str) -> dict:
    """What the first-response checklist concluded for the live panel: the
    domain's required logs with provided/missing + how each was filled, the
    required-info items, and what the customer will be asked for."""
    def _entries(sec):
        return [{"item": e.get("item", ""), "provided": bool(e.get("provided")),
                 "value": str(e.get("value") or "")[:160],
                 "source": e.get("source") or ("" if not e.get("provided") else "case text")}
                for e in fills.get(sec, [])]
    req_logs = _entries("required_log")
    req_info = _entries("required_info")
    general = fills.get("general_info", [])
    asks: list[str] = []
    try:
        from .composer import _INFO_ASKS
        for m in (getattr(analysis, "missing_info", None) or []):
            ask = _INFO_ASKS.get(m.get("item") if isinstance(m, dict) else str(m))
            if ask:
                asks.append(ask)
    except Exception:
        pass
    asks += [e["item"] for e in req_logs if not e["provided"]]
    ask_which = subcategory_ask(domain, subcat, getattr(analysis, "wifi_or_bt", ""))
    if ask_which:
        asks.append(ask_which)
    check = getattr(analysis, "driver_check", "")
    latest = getattr(analysis, "latest_driver", "")
    if latest and check in ("outdated", "unknown"):
        asks.append(("the driver version in use and " if check == "unknown" else "")
                    + f"validation on the latest driver release {latest}")
    if any(_REGRESSION_ITEM_RE.search(str(e.get("item", ""))) and not e.get("provided")
           for e in general):
        asks.append(REGRESSION_ASK)
    return {
        "domain": domain, "subcategory": subcat, "subcategory_rule": subcat_rule,
        "driver_check": check, "latest_driver": latest,
        "last_good_version": str(getattr(analysis, "last_good_version", "") or ""),
        "required_logs": req_logs,
        "missing_logs": [e["item"] for e in req_logs if not e["provided"]],
        "required_info": req_info,
        "general": {"provided": sum(1 for e in general if e.get("provided")),
                    "total": len(general)},
        "asks": asks,
        "mode": getattr(analysis, "mode", ""),
        "log_request_reason": getattr(analysis, "log_request_reason", ""),
    }


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _render_entries(entries: list[dict]) -> list[str]:
    """Checked items first (easier to scan), then the asks, notes last."""
    checked, unchecked, notes = [], [], []
    for e in entries:
        if str(e["item"]).lower().startswith("note:"):
            notes.append(f"  {e['item']}")
        elif e.get("provided"):
            checked.append(f"  [✓] {e['item']} — provided: {e['value']}")
        elif _REGRESSION_ITEM_RE.search(str(e["item"])):
            # The open regression item asks for the PASSING version, not
            # for the example BKC table.
            unchecked.append(f"  [ ] {e['item']} — please provide {REGRESSION_ASK}")
        else:
            hint = f" ({e['example']})" if e.get("example") else ""
            unchecked.append(f"  [ ] {e['item']} — please provide{hint}")
    return checked + unchecked + notes


def render_checklist_body(domain: str, fills: dict, subcat: str = "",
                          radio: Optional[str] = "wifi") -> list[str]:
    """The checklist sections shared by first_response and the request modes."""
    data = load_checklist(radio)
    dom = data["domains"].get(domain) or data["domains"][FALLBACK_DOMAIN]
    label = f"{domain} — {subcat}" if subcat and subcat != domain else domain
    parts: list[str] = []
    parts.append("=== General Info ===")
    parts += _render_entries(fills.get("general_info", []))
    if fills.get("required_log"):
        parts += ["", f"=== Required Log ({label}) ==="]
        parts += _render_entries(fills["required_log"])
    info_lines = _render_entries(fills.get("required_info", []))
    ask = subcategory_ask(domain, subcat, radio)
    if ask:
        info_lines.insert(0, f"  [ ] {ask}")
    if info_lines:
        parts += ["", f"=== Required Info ({label}) ==="] + info_lines
    triage = [e for e in (dom.get("initial_triage") or [])
              if _entry_in_subcat(e, subcat)]
    if triage:
        parts += ["", "=== Please verify (initial triage) ==="]
        for e in triage:
            hint = f" ({e['example']})" if e.get("example") else ""
            parts.append(f"  - {e['item']}{hint}")
    return parts


def render_first_response(analysis, fills: dict) -> list[str]:
    domain = getattr(analysis, "issue_domain", "") or FALLBACK_DOMAIN
    radio = getattr(analysis, "wifi_or_bt", "")
    data = load_checklist(radio)
    desc = (data["domains"].get(domain) or {}).get("description", "")
    subject = getattr(analysis, "subject", "") or ""
    parts = [
        "Hello,",
        "",
        "Thank you for reporting this issue"
        + (f" ({subject})" if subject else "") + ".",
        "",
        f"Based on the report, we are treating this as a {domain} issue"
        + (f" ({desc})" if desc else "") + ".",
        "To speed up debugging, please review the checklist below: items "
        "marked [✓] we already have from your report; please provide "
        "the items marked [ ] and go through the verification steps.",
        "",
    ]
    parts += render_checklist_body(domain, fills,
                                   getattr(analysis, "issue_subcategory", ""), radio)
    # Latest-driver ask (composer owns the customer-facing wording; the
    # request_* drafts use the same lines).
    from .composer import latest_driver_lines
    driver = latest_driver_lines(analysis)
    if driver:
        parts += [""] + driver
    parts += ["",
              "Thank you — we will proceed as soon as the missing items are "
              "available."]
    return parts
