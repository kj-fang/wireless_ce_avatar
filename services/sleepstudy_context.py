"""
What a Sleep Study report says about the machine and about each standby,
beyond the blockers the analysis is built on, read the same way from the
HTML report and from the XML one (sleepstudy_xml maps the XML into the
HTML's shape):

  system_identity(payload)   computer, model, BIOS, OS, battery health
  machine_check(identity, paths)
                             whether the driver log comes from that computer
                             (capture folders are named <host>_<date>...)
  standby_context(raw, battery)
                             one session: what ended it, time per PDC phase,
                             drain per hour, phase offenders, activators,
                             HW-DRIPS (SoC) blockers, standby settings

Every value that a report does not carry is said to be missing, with the
reason, never left blank or guessed: for a session with DRIPS data, only the
XML report records time per PDC phase and phase offenders, and a simulated or
relative-capacity battery gives no drain in mW.

Times in the report's blocker data (ActiveTime) are 100 ns ticks; session
Duration is in microseconds. Standard library only.
"""
from __future__ import annotations

import html
import os
import re
from typing import Optional

TOP_ACTIVATORS = 5
TOP_SOC_BLOCKERS = 5
# A phase breakdown that adds up to less than this share of the session is
# not a breakdown (the HTML lists two phases with blocking time only).
PHASE_COVERAGE_MIN_PCT = 50.0
_CAPTURE_HOST = re.compile(r"^([A-Za-z0-9][A-Za-z0-9-]{2,})_\d{2}-\d{2}-\d{4}_")


def _num(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _group(raw: dict, name: str) -> list:
    for g in raw.get("BlockerGroups") or []:
        if g.get("Name") == name:
            return g.get("Blockers") or []
    return []


def _meta(raw: dict) -> dict:
    return {str(v.get("Key")): v.get("Value") for v in (raw.get("Metadata") or {}).get("Values") or []}


# ── The machine ───────────────────────────────────────────────────────────────

def system_identity(payload: dict) -> dict:
    """The computer the report was taken on, and its battery's health."""
    si = payload.get("SystemInformation") or {}
    out = {
        "computer": str(si.get("ComputerName") or ""),
        "manufacturer": str(si.get("SystemManufacturer") or "").strip(),
        "model": str(si.get("SystemProductName") or "").strip(),
        "bios": " ".join(x for x in (str(si.get("BIOSVersion") or ""), f"({si.get('BIOSDate')})"
                                     if si.get("BIOSDate") else "") if x),
        "os": str(si.get("OSVer") or si.get("OSBuild") or ""),
        "battery": None,
    }
    bats = payload.get("Batteries") or []
    if bats:
        b = bats[0]
        design, full = _num(b.get("DesignCapacity")), _num(b.get("FullChargeCapacity"))
        relative = bool(b.get("RelativeCapacity"))
        simulated = str(b.get("Chemistry") or "").lower() == "fake" or "simulated" in str(b.get("Id") or "").lower()
        out["battery"] = {
            "name": " ".join(x for x in (str(b.get("Manufacturer") or "").strip(), str(b.get("Id") or "")) if x),
            "design_mwh": None if relative else int(design),
            "full_mwh": None if relative else int(full),
            "health_pct": round(100 * full / design, 1) if design > 0 and not relative and not simulated else None,
            "cycles": int(_num(b.get("CycleCount"))) if b.get("CycleCount") not in (None, "") else None,
            "relative": relative, "simulated": simulated,
        }
    return out


def capture_hosts(paths) -> list:
    """Computer names in capture folder names along `paths` (WRT and Avatar
    captures are <host>_<DD-MM-YYYY>_...)."""
    hosts = []
    for path in paths or []:
        for part in re.split(r"[\\/]", str(path or "")):
            m = _CAPTURE_HOST.match(part)
            if m and m.group(1) not in hosts:
                hosts.append(m.group(1))
    return hosts


def machine_check(identity: dict, paths) -> dict:
    """match / mismatch / unknown, between the report's computer and the
    computers named in the driver-log capture folders along `paths` (the
    captures the analysis read, when the caller knows them). A match needs
    every one of them to be the report's computer; with another computer
    among them it is a mismatch, marked "mixed"."""
    computer = (identity or {}).get("computer") or ""
    hosts = capture_hosts(paths)
    if not computer or not hosts:
        why = ("the report does not name its computer" if not computer else
               "the driver log's folder does not name the computer it was captured on")
        return {"status": "unknown", "report_computer": computer, "log_computers": hosts,
                "message": f"Not checked: {why}."}
    others = [h for h in hosts if h.lower() != computer.lower()]
    if not others:
        return {"status": "match", "report_computer": computer, "log_computers": hosts,
                "message": f"The driver log comes from the report's computer ({computer})."}
    if len(others) < len(hosts):
        # Captures of the report's computer AND of another one: lines from both
        # may sit in one excerpt, so the log is not certified as the report's.
        return {"status": "mismatch", "mixed": True, "report_computer": computer, "log_computers": hosts,
                "message": (f"The driver log holds captures from more than one computer: {computer} "
                            f"(the report's) and {', '.join(others)}. Lines captured on "
                            f"{', '.join(others)} do not describe this report's sessions.")}
    return {"status": "mismatch", "report_computer": computer, "log_computers": hosts,
            "message": (f"The Sleep Study report is from {computer}, but the driver log was captured on "
                        f"{', '.join(hosts)}. The two describe different machines: the driver log cannot "
                        "explain this report's sessions.")}


# ── One standby ───────────────────────────────────────────────────────────────

def _capacity(raw: dict, meta: dict, name: str) -> Optional[float]:
    """One remaining-capacity reading of a session; None when the report does
    not carry it. The XML and static reports keep it on the session, the HTML
    report's sessions under Metadata (Battery.<name>, what
    sleepstudy_analyzer.build_session_summary reads)."""
    found = []
    for value in (raw.get(name), meta.get(f"Battery.{name}")):
        if value in (None, ""):
            continue
        try:
            found.append(float(value))
        except (TypeError, ValueError):
            continue
    return next((v for v in found if v > 0), found[0] if found else None)


def _leaves(blockers: list, min_time: float) -> list:
    """The deepest blockers holding at least `min_time`: a parent is listed
    only when none of its children holds that much (it repeats their time)."""
    out = []
    for b in blockers:
        held = [k for k in _leaves(b.get("Children") or [], min_time)]
        if held:
            out += held
        elif _num(b.get("ActiveTime")) >= min_time:
            out.append(b)
    return out


def standby_context(raw: Optional[dict], battery: Optional[dict] = None) -> dict:
    """The report's view of one standby, beyond its blockers; {} without a session."""
    if not raw:
        return {}
    dur_us = _num(raw.get("Duration"))
    hours = dur_us / 3.6e9 if dur_us > 0 else 0.0
    meta = _meta(raw)
    ctx: dict = {"duration_h": round(hours, 3)}

    # What ended it.
    ctx["exit_reason"] = str(raw.get("ExitReason") or meta.get("Info.ExitReason") or "")
    ctx["exit_detail"] = " · ".join(str(raw[k]) for k in ("CsExitReasonPdcSignalReasonName",
                                                         "CsExitReasonPdcSignalReasonDetails") if raw.get(k))
    ctx["enter_reason"] = str(raw.get("EnterReason") or "")

    # Drain per hour.
    on_ac = bool(raw.get("OnAc"))
    entry = _capacity(raw, meta, "EntryRemainingCapacity")
    exit_ = _capacity(raw, meta, "ExitRemainingCapacity")

    def shown(value) -> str:
        return "no reading" if value is None else f"{value:g}"
    bat = battery or {}
    if on_ac:
        ctx["drain"] = {"status": "on_ac", "text": "On AC (charging): no battery drain to measure."}
    elif bat.get("simulated") or bat.get("relative"):
        ctx["drain"] = {"status": "relative", "text": (
            "Not measurable: the report's battery is simulated or reports relative capacity "
            f"({shown(entry)} → {shown(exit_)}), not mWh.")}
    elif hours <= 0 or entry is None or entry <= 0:
        ctx["drain"] = {"status": "unknown", "text": "Not measurable: the report gives no capacity for this session."}
    elif exit_ is None:
        # A drain needs both ends: a missing exit reading is not an empty battery.
        ctx["drain"] = {"status": "unknown", "text": (
            "Not measurable: the report gives no capacity at the end of this session "
            f"(at entry: {entry:,.0f} mWh).")}
    else:
        used = entry - exit_
        ctx["drain"] = {"status": "ok", "mwh": round(used, 1), "mw": round(used / hours, 1),
                        "text": f"{used / hours:,.0f} mW ({used:,.0f} mWh over {hours:.2f} h)"}

    # Time per PDC phase (for a session with DRIPS data, XML only: the HTML
    # lists its phases with blocking time).
    phases, offenders = [], []
    for b in _group(raw, "PDC Phases"):
        name = str(b.get("Name") or "")
        if name.endswith("Phase"):
            share = 100 * _num(b.get("ActiveTime")) / 10 / dur_us if dur_us > 0 else 0.0
            phases.append({"phase": name, "pct": round(share, 1)})
        elif b.get("Children"):
            offenders.append({"group": name, "offenders": [
                {"name": str(c.get("Name") or ""), "pct": round(_num(c.get("ActiveTimePercent")), 1),
                 "under": [str(g.get("Name") or "") for g in c.get("Children") or []][:3]}
                for c in b["Children"]]})
    covered = sum(p["pct"] for p in phases)
    if phases and covered >= PHASE_COVERAGE_MIN_PCT:
        ctx["phases"] = {"status": "ok", "items": sorted((p for p in phases if p["pct"] > 0),
                                                         key=lambda p: -p["pct"])}
    else:
        ctx["phases"] = {"status": "missing", "text": (
            "The report records no time per PDC phase for this session: HTML reports "
            "do so only for sessions without DRIPS data, and XML reports (powercfg /sleepstudy /xml) only for sessions with DRIPS data.")}
    ctx["phase_offenders"] = offenders

    # Activators: who asked the system to stay up.
    acts = sorted(_group(raw, "Activators"), key=lambda b: -_num(b.get("ActiveTime")))
    ctx["activators"] = [{"name": str(a.get("Name") or ""),
                          "seconds": round(_num(a.get("ActiveTime")) / 1e7, 1),
                          "pct": round(100 * _num(a.get("ActiveTime")) / 10 / dur_us, 1) if dur_us > 0 else 0.0}
                         for a in acts if _num(a.get("ActiveTime")) >= 1e6][:TOP_ACTIVATORS]   # 0.1 s and up

    # HW DRIPS: the SoC blockers that held time.
    leaves = _leaves(_group(raw, "SOC Subsystems"), 1e7)   # 1 s, in 100 ns ticks
    leaves.sort(key=lambda b: -_num(b.get("ActiveTime")))
    seen, soc = set(), []
    for b in leaves:
        name = str(b.get("Name") or "").replace("NoHwDrips.", "")
        if name not in seen:
            seen.add(name)
            soc.append({"name": name, "seconds": round(_num(b.get("ActiveTime")) / 1e7, 1)})
    ctx["hw_drips_blockers"] = soc[:TOP_SOC_BLOCKERS]

    # Standby settings and counters that change how a session reads.
    settings = {}
    for key, label in (("Settings.DisconnectedStandby", "disconnected_standby"),
                       ("Settings.EnergySaverInStandby", "energy_saver_in_standby"),
                       ("Settings.Hibernate.IsHibernateEnabled", "hibernate_enabled"),
                       ("Settings.Hibernate.HibernateTimeoutInSeconds", "hibernate_timeout_s"),
                       ("Info.DirectedDripsTransitionCount", "directed_drips_transitions"),
                       ("Info.PreVetoCount", "pep_pre_vetoes"),
                       ("EventLog.LidState", "lid"), ("EventLog.ExternalMonitorState", "external_monitor")):
        if meta.get(key) not in (None, ""):
            settings[label] = meta[key]
    ctx["settings"] = settings
    return ctx


# ── Text for the agent, HTML for people ───────────────────────────────────────

def _on_off(value) -> str:
    return "on" if str(value).strip().lower() in ("1", "true", "on", "yes") else "off"


def settings_text(settings: dict) -> list:
    """The settings as "Label: value" a person reads without the report's keys."""
    out = []
    if "lid" in settings:
        out.append(f"Lid: {settings['lid']}")
    if "external_monitor" in settings:
        out.append(f"External monitor: {settings['external_monitor']}")
    if "disconnected_standby" in settings:
        out.append(f"Disconnected standby: {_on_off(settings['disconnected_standby'])}")
    if "energy_saver_in_standby" in settings:
        out.append(f"Energy saver in standby: {_on_off(settings['energy_saver_in_standby'])}")
    if "hibernate_enabled" in settings:
        hib = _on_off(settings["hibernate_enabled"])
        timeout = _num(settings.get("hibernate_timeout_s"), -1)
        if hib == "on" and timeout > 0:
            hib += f", after {timeout / 3600:g} h" if timeout >= 3600 else f", after {timeout:g} s"
        elif hib == "on" and timeout == 0:
            hib += ", no timeout set"
        out.append(f"Hibernate: {hib}")
    if "directed_drips_transitions" in settings:
        out.append(f"Directed DRIPS transitions: {settings['directed_drips_transitions']}")
    if "pep_pre_vetoes" in settings:
        out.append(f"PEP pre-vetoes: {settings['pep_pre_vetoes']}")
    return out


def context_text(ctx: dict) -> str:
    if not ctx:
        return ""
    lines = [f"Ended by: {ctx['exit_reason'] or 'not recorded'}" + (f" ({ctx['exit_detail']})" if ctx["exit_detail"] else "") + ".",
             f"Drain per hour: {ctx['drain']['text']}"]
    ph = ctx["phases"]
    if ph["status"] == "ok":
        lines.append("Time per PDC phase: " + ", ".join(f"{p['phase']} {p['pct']}%" for p in ph["items"]))
    for g in ctx["phase_offenders"]:
        lines.append(f"{g['group']}: " + ", ".join(
            f"{o['name']} {o['pct']}%" + (f" ({', '.join(o['under'])})" if o["under"] else "") for o in g["offenders"]))
    lines.append("Top activators: " + (", ".join(f"{a['name']} {a['seconds']} s ({a['pct']}%)" for a in ctx["activators"])
                                      or "none with active time"))
    lines.append("HW DRIPS (SoC) blockers: " + (", ".join(f"{b['name']} {b['seconds']} s" for b in ctx["hw_drips_blockers"])
                                               or "none holding 1 s or more"))
    if ctx["settings"]:
        lines.append("Settings: " + "; ".join(settings_text(ctx["settings"])))
    return "\n".join(lines)


_PHASE_COLORS = ["#2563eb", "#16a34a", "#f59e0b", "#dc2626", "#7c3aed", "#0891b2", "#db2777", "#65a30d"]


def context_html(ctx: dict) -> str:
    """The "Standby context" block of a session card."""
    if not ctx:
        return ""
    esc = lambda v: html.escape(str(v), quote=True)
    rows = []
    rows.append(("Ended by", esc(ctx["exit_reason"] or "not recorded")
                 + (f"<br><small>{esc(ctx['exit_detail'])}</small>" if ctx["exit_detail"] else "")))
    drain = ctx["drain"]
    rows.append(("Drain per hour", f"<b>{esc(drain['text'])}</b>" if drain["status"] == "ok"
                 else f"<span class='ssx-muted'>{esc(drain['text'])}</span>"))
    ph = ctx["phases"]
    if ph["status"] == "ok":
        bar = "".join(f"<i style='width:{max(p['pct'], 0.5):.1f}%;background:{_PHASE_COLORS[i % len(_PHASE_COLORS)]}' "
                      f"title='{esc(p['phase'])} {p['pct']}%'></i>" for i, p in enumerate(ph["items"]))
        legend = " ".join(f"<span><b style='background:{_PHASE_COLORS[i % len(_PHASE_COLORS)]}'></b>"
                          f"{esc(p['phase'])} {p['pct']}%</span>" for i, p in enumerate(ph["items"]))
        rows.append(("Time per PDC phase", f"<div class='ssx-bar'>{bar}</div><div class='ssx-legend'>{legend}</div>"))
    # A report without phase residency (the HTML one) gets no row: the JSON
    # still says why (phases.status "missing").
    if ctx["phase_offenders"]:
        rows.append(("Phase offenders", "<br>".join(
            f"{esc(g['group'])}: " + ", ".join(
                f"<b>{esc(o['name'])}</b> {o['pct']}%" + (f" ({esc(', '.join(o['under']))})" if o["under"] else "")
                for o in g["offenders"]) for g in ctx["phase_offenders"])))
    rows.append(("Top activators", ", ".join(f"<b>{esc(a['name'])}</b> {a['seconds']} s ({a['pct']}%)"
                                            for a in ctx["activators"])
                 or "<span class='ssx-muted'>none with active time</span>"))
    rows.append(("HW DRIPS (SoC) blockers", ", ".join(f"{esc(b['name'])} {b['seconds']} s" for b in ctx["hw_drips_blockers"])
                 or "<span class='ssx-muted'>none holding 1 s or more</span>"))
    if ctx["settings"]:
        rows.append(("Settings", " · ".join(esc(s) for s in settings_text(ctx["settings"]))))
    body = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in rows)
    return f"<div class='ssx-context'><div class='ssx-title'>Standby context (from the Sleep Study report)</div><table>{body}</table></div>"


def system_card_html(identity: dict, check: dict, source_format: str) -> str:
    """The "System" card at the top of the report."""
    esc = lambda v: html.escape(str(v), quote=True)
    bat = identity.get("battery")
    if not bat:
        battery = "<span class='ssx-muted'>not in the report</span>"
    elif bat["simulated"] or bat["relative"]:
        battery = f"{esc(bat['name'])} · <span class='ssx-muted'>simulated or relative-capacity battery: no health or mWh</span>"
    else:
        battery = (f"{esc(bat['name'])} · health <b>{bat['health_pct']}%</b> "
                   f"({bat['full_mwh']:,} of {bat['design_mwh']:,} mWh)"
                   + (f" · {bat['cycles']} cycles" if bat.get("cycles") else ""))
    cells = [("Computer", esc(identity.get("computer") or "not in the report")),
             ("Model", esc(" ".join(x for x in (identity.get("manufacturer"), identity.get("model")) if x) or "not in the report")),
             ("BIOS", esc(identity.get("bios") or "not in the report")),
             ("OS", esc(identity.get("os") or "not in the report")),
             ("Battery", battery),
             ("Report format", esc(source_format.upper() or "HTML"))]
    grid = "".join(f"<div class='ssx-cell'><span>{k}</span><b>{v}</b></div>" for k, v in cells)
    status = (check or {}).get("status", "unknown")
    banner = {
        "match": f"<div class='ssx-ok'>✔ {esc(check['message'])}</div>",
        "mismatch": (f"<div class='ssx-alert'>⚠ <b>Different machines</b>: report from "
                     f"{esc(check['report_computer'])}, driver log from {esc(', '.join(check['log_computers']))}"
                     " — the log cannot explain this report.</div>"),
    }.get(status, f"<div class='ssx-note'>{esc((check or {}).get('message') or 'Machine not checked.')}</div>")
    return f"<div class='ssx-system'><div class='ssx-title'>System</div><div class='ssx-grid'>{grid}</div>{banner}</div>"



def _md_cell(value) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def system_card_md(identity: dict, check: dict, source_format: str) -> str:
    """The System card as plain Markdown, for report.md: the same fields as
    system_card_html(), one "- **Label:** value" item each."""
    bat = identity.get("battery")
    if not bat:
        battery = "not in the report"
    elif bat["simulated"] or bat["relative"]:
        battery = f"{bat['name']} · simulated or relative-capacity battery: no health or mWh"
    else:
        battery = (f"{bat['name']} · health **{bat['health_pct']}%** "
                   f"({bat['full_mwh']:,} of {bat['design_mwh']:,} mWh)"
                   + (f" · {bat['cycles']} cycles" if bat.get("cycles") else ""))
    fields = [("Computer", identity.get("computer") or "not in the report"),
              ("Model", " ".join(x for x in (identity.get("manufacturer"), identity.get("model")) if x)
               or "not in the report"),
              ("BIOS", identity.get("bios") or "not in the report"),
              ("OS", identity.get("os") or "not in the report"),
              ("Battery", battery),
              ("Report format", source_format.upper() or "HTML")]
    status = (check or {}).get("status", "unknown")
    if status == "match":
        banner = f"✔ {check['message']}"
    elif status == "mismatch":
        banner = (f"⚠ **Different machines**: report from {check['report_computer']}, driver log from "
                  f"{', '.join(check['log_computers'])}: the log cannot explain this report.")
    else:
        banner = (check or {}).get("message") or "Machine not checked."
    return "\n".join(["#### System", ""] + [f"- **{k}:** {v}" for k, v in fields] + ["", banner])


def context_md(ctx: dict) -> str:
    """The "Standby context" block as a Markdown table (Item | Value), for
    report.md: the same rows as context_html()."""
    if not ctx:
        return ""
    rows = [("Ended by", (ctx["exit_reason"] or "not recorded")
             + (f" ({ctx['exit_detail']})" if ctx["exit_detail"] else ""))]
    drain = ctx["drain"]
    rows.append(("Drain per hour", f"**{drain['text']}**" if drain["status"] == "ok" else drain["text"]))
    ph = ctx["phases"]
    if ph["status"] == "ok":
        rows.append(("Time per PDC phase", ", ".join(f"{p['phase']} {p['pct']}%" for p in ph["items"])))
    if ctx["phase_offenders"]:
        rows.append(("Phase offenders", "; ".join(
            f"{g['group']}: " + ", ".join(
                f"**{o['name']}** {o['pct']}%" + (f" ({', '.join(o['under'])})" if o["under"] else "")
                for o in g["offenders"]) for g in ctx["phase_offenders"])))
    rows.append(("Top activators", ", ".join(f"**{a['name']}** {a['seconds']} s ({a['pct']}%)"
                                             for a in ctx["activators"]) or "none with active time"))
    rows.append(("HW DRIPS (SoC) blockers", ", ".join(f"{b['name']} {b['seconds']} s" for b in ctx["hw_drips_blockers"])
                 or "none holding 1 s or more"))
    if ctx["settings"]:
        rows.append(("Settings", " · ".join(settings_text(ctx["settings"]))))
    return "\n".join(["**Standby context** (from the Sleep Study report)", "", "| Item | Value |", "|---|---|"]
                     + [f"| {k} | {_md_cell(v)} |" for k, v in rows])


CSS = (
    ".ssx-system,.ssx-context{background:#fff;border:1px solid #dbe3ef;border-radius:12px;padding:12px 16px;margin:14px 0}"
    ".ssx-context{background:#f8fafc;border-radius:10px;padding:10px 14px}"
    ".ssx-title{font-size:.72rem;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:#0b5cad;margin-bottom:8px}"
    ".ssx-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px 16px}"
    ".ssx-cell span{display:block;font-size:.75rem;color:#64748b}.ssx-cell b{font-weight:600;color:#1f2937;word-break:break-word}"
    ".ssx-alert,.ssx-ok,.ssx-note{display:inline-block;margin-top:8px;padding:2px 10px;border-radius:999px;"
    "font-size:.8rem;line-height:1.6}"
    ".ssx-alert{background:#fef2f2;border:1px solid #fca5a5;color:#991b1b}"
    ".ssx-ok{background:#f0fdf4;border:1px solid #86efac;color:#166534}"
    ".ssx-note{background:#f8fafc;border:1px solid #e2e8f0;color:#64748b}"
    ".ssx-context table{width:100%;border-collapse:collapse;font-size:.88rem;margin:0}"
    ".ssx-context th{width:190px;text-align:left;font-weight:600;color:#475569;background:transparent;border:0;"
    "border-top:1px solid #e5e7eb;padding:6px 8px;vertical-align:top}"
    ".ssx-context td{border:0;border-top:1px solid #e5e7eb;padding:6px 8px}"
    ".ssx-muted{color:#64748b}"
    ".ssx-bar{display:flex;height:12px;border-radius:6px;overflow:hidden;background:#e5e7eb;margin:2px 0 6px}"
    ".ssx-bar i{display:block;height:100%}"
    ".ssx-legend{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:.8rem;color:#334155}"
    ".ssx-legend b{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px;vertical-align:-1px}"
    "@media (max-width:700px){.ssx-grid{grid-template-columns:1fr}.ssx-context th{width:auto}}"
)
