"""
Turn one IPS case or one Jira bug into comparable facts.

The two systems describe the same things in different words: "Wi-Fi 7
module (BE211)" in a form field, "[BE211]" in a title, "PTL" or "Panther
Lake" for the platform. make_issue() brings both to the same names, so a case
of one customer can be compared with a bug another customer reported.

Pure functions, no network. Keep customer data out of this file: the
repository is public, the facts live in the local database (db.py).
"""

from __future__ import annotations

import html
import re
import unicodedata
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# platform and card
# ---------------------------------------------------------------------------
# abbreviation as written in titles -> the name the form fields use
_PLATFORM_SHORT = {
    "PTL": "Panther Lake", "NVL": "Nova Lake", "WCL": "Wildcat Lake", "LNL": "Lunar Lake",
    "ARL": "Arrow Lake", "MTL": "Meteor Lake", "RPL": "Raptor Lake", "ADL": "Alder Lake",
    "TGL": "Tiger Lake", "TWL": "Twin Lake", "BTL": "Bartlett Lake",
}
_PLATFORM_SHORT_RE = re.compile(
    r"(?<![A-Za-z])(" + "|".join(_PLATFORM_SHORT) + r")(?=$|[^A-Za-z]|[HUSP](?![a-z]))")
_PLATFORM_LONG_RE = re.compile(r"\b([A-Z][a-z]+ Lake)\b")
_NO_VALUE = {"", "none", "unassigned", "agnostic", "other", "unknown", "tbd", "na", "n/a", "-", "."}

_CARD_RE = re.compile(r"(?<![A-Za-z0-9])(AX|BE)[ -]?(\d{3,4})(?:x|X)?(?![0-9])")


def _clean(value: Any) -> str:
    text = html.unescape(str(value or ""))
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).strip()


def _split(value: Any) -> list[str]:
    """A multi-select field: "A;B" (IPS) or a list of names (Jira)."""
    items = value if isinstance(value, (list, tuple)) else str(value or "").split(";")
    return [c for c in (_clean(i) for i in items) if c.lower() not in _NO_VALUE]


def platforms_of(field: Any, text: str = "") -> list[str]:
    """Platform names. The form field wins; the title is read only when the
    field says nothing ("Unassigned", "Agnostic")."""
    found: list[str] = []
    for item in _split(field):
        m = _PLATFORM_LONG_RE.search(item)
        found.append(m.group(1) if m else item)
    if not found:
        found = _PLATFORM_LONG_RE.findall(text or "")
        found += [_PLATFORM_SHORT[m] for m in _PLATFORM_SHORT_RE.findall(text or "")]
        found = [f for f in found if f in _PLATFORM_SHORT.values()]
    return sorted(set(found))


def cards_of(field: Any, text: str = "") -> list[str]:
    """Wi-Fi card models (BE211, AX211, ...). The silicon stepping in front of
    the model is dropped: the same card on two steppings is the same card."""
    for source in (" ; ".join(_split(field)), text or ""):
        found = {a + b for a, b in _CARD_RE.findall(source)}
        if found:
            return sorted(found)
    return []


def customer_of(oem: Any) -> str:
    """The OEM, without its product line ("Maker - Laptop" -> "Maker"): two
    product lines of one maker are one customer for a warning. "" when the
    form does not name one; match.Index then looks at the title and account."""
    for value in _split(oem):
        name = re.split(r"\s+-\s+|\s*_", value)[0].strip()
        if name.lower() not in _NO_VALUE:
            return name
    return ""


def radio_of(subcategory: str, text: str = "", project: str = "") -> str:
    """wifi | bt | other"""
    sub = (subcategory or "").lower()
    if project == "BT" or "bluetooth" in sub:
        return "bt"
    if project == "WIFI" or "wifi" in sub or "wi-fi" in sub:
        return "wifi"
    if re.search(r"bluetooth|\bBT\b", text or ""):
        return "bt"
    if re.search(r"wi-?fi|wlan", text or "", re.I):
        return "wifi"
    return "other"


# ---------------------------------------------------------------------------
# test scenario and fail symptom
# ---------------------------------------------------------------------------
# What was being done / what went wrong. Broad on purpose: these only bring
# candidates together, the AI check (judge.py) decides whether two issues
# really are alike. Titles and descriptions mix English and Chinese.
SCENARIOS = {
    "modern standby (S0ix)": r"modern standby|connected standby|\bS0i[x3]\b|\bMS\b(?= (?:cycl|stress|test|resume|exit|enter))|\bDRIPS\b|sleep ?study|\bs0\b",
    "sleep / hibernate": r"\bS[345]\b|S3S4|S4S5|hibernat|sleep|suspend|resume|wake ?up|休眠|睡眠|待机|待機|唤醒|喚醒",
    "reboot / power cycle": r"re-?boot|restart|warm ?boot|cold ?boot|power (?:cycl|on|off)|shut ?down|重启|重開|重啟|开机|開機|关机|關機|\bWB\b|\bCB\b",
    "driver install / update": r"(?:install|uninstall|updat|upgrad|rollback|roll back)\w*|安装|安裝|更新|升级|升級|卸载",
    "roaming": r"roam|漫游|漫遊",
    "throughput test": r"throughput|\bT-?put\b|iperf|ixchariot|chariot|\bTP\b(?= test| fail| low)|speed ?test|测速|測速|吞吐",
    "video / streaming": r"youtube|streaming|video (?:play|call|conf)|netflix|teams|zoom|视频|視頻|影片|播放",
    "wireless display": r"miracast|wi-?di\b|wireless display|second screen|\bWFD\b|\bP2P\b|投屏|screen cast|cast screen",
    "mobile hotspot": r"hot ?spot|soft ?ap|\bICS\b|热点|熱點",
    "wake on LAN": r"wake[- ]on|\bWoW?L(?:AN)?\b|magic packet",
    "airplane mode / radio off": r"air ?plane|flight mode|radio (?:on|off)|飞行模式|飛航|rfkill|disable[/ ]*enable|enable[/ ]*disable|toggl",
    "dock / lid / AC change": r"\bdock|\blid\b|adapter (?:plug|unplug|in|out)|\bAC/DC\b|plug(?:ged)? ?(?:in|out)|合盖|合蓋",
    "RF / antenna test": r"\bOTA\b|\bTRP\b|\bTIS\b|\bEVM\b|conducted|antenna|sensitivity|\bRF\b|\bSAR\b|\bPPAG\b|\bTAS\b|desense|天线|天線|射频",
    "wireless sensing": r"sensing|presence|proximity|human detect|\bWoA\b|walk[- ]?away",
    "Bluetooth audio": r"head ?set|head ?phone|ear ?(?:bud|phone)|speaker|\bA2DP\b|\bHFP\b|LE ?audio|\bLC3\b|耳机|耳機|airpods",
    "Bluetooth mouse / keyboard": r"mouse|keyboard|\bHID\b|鼠标|滑鼠|键盘|鍵盤",
    "Bluetooth pairing": r"pair(?:ing|ed)?\b|swift pair|fast pair|配对|配對",
    "multi-link (Wi-Fi 7)": r"\bMLO\b|\bEMLSR\b|\beMLSR\b|multi-?link|\bSTR\b",
    "6 GHz": r"\b6 ?G(?:Hz)?\b|\bUHB\b|\b6E\b",
    "enterprise security": r"802\.?1x|\bEAP\b|enterprise|radius|\bWPA3\b|\bSAE\b|certificate",
    "BIOS / vPro management": r"\bAMT\b|\bvPro\b|\bCSME\b|\bUEFI\b|\bPXE\b",
    "stress test": r"stress|\bWHCK\b|\bHLK\b|burn[- ]?in|overnight|long ?run|\d{2,5} ?(?:cycles|loops|times)|压力|壓力",
}

SYMPTOMS = {
    "blue screen": r"\bBSOD\b|blue ?screen|bug ?check|\b0x(?:0+)?(?:9F|7E|D1|133|50|3B|A|10D|124|1A|19|EF|139)\b|蓝屏|藍屏|蓝底|系統崩潰",
    "yellow bang / device error": r"yellow ?(?:bang|mark|exclam)|\bYB\b|\bcode ?(?:10|43|45|28|31|52)\b|ErrorCode|感叹号|驚嘆號|黄标|黃標|device (?:can ?not|can't) start",
    "device missing": r"(?:device|adapter|wi-?fi|wlan|bt|bluetooth|module|card|icon)\W+(?:\w+\W+){0,4}?(?:lost|missing|disappear\w*|not (?:found|detected|recogni\w+|show\w*)|gone|vanish\w*)|can ?not (?:find|detect) (?:wi-?fi|bt|bluetooth|wlan)|no (?:wi-?fi|bt|bluetooth|wlan)(?: icon| device| adapter)|丢失|消失|不见|找不到|掉卡",
    "disconnect": r"dis-?connect|drop(?:s|ped|ping)? (?:off|connection|link)|connection (?:lost|drop)|lost connection|link ?loss|断线|斷線|断开|斷開|掉线|掉線|断连|5002|deauth",
    "cannot connect": r"(?:can ?not|can't|unable to|fail(?:s|ed|ure)?(?: to)?|couldn't|could not|won't|not able to)\W+(?:\w+\W+){0,3}?(?:re-?connect|connect|associat|authenticat|join|pair)|connect(?:ion)? (?:fail|error|issue|problem)|无法连接|無法連|连不上|連不上|连接失败|not (?:re)?connect",
    "slow reconnect": r"(?:re-?connect|connect|resume|scan)\w*\W+(?:\w+\W+){0,6}?(?:slow|delay|long(?:er)?|took|takes|over \d+ ?s|more than \d+ ?s|\d+ ?sec)|(?:slow|long|delay)\w*\W+(?:\w+\W+){0,4}?(?:re-?connect|connect)",
    "low throughput": r"(?:low|poor|slow|drop|bad|degrad|worse|below|under|fail)\w*\W+(?:\w+\W+){0,4}?(?:throughput|t-?put|speed|\bTP\b|performance)|(?:throughput|t-?put|speed|\bTP\b)\W+(?:\w+\W+){0,5}?(?:low|poor|slow|drop|fail|degrad|bad|unstable|worse|below|zero)|速度慢|降速|掉速",
    "high latency / lag": r"latency|\blag|jitter|ping (?:loss|time|spike|fail)|packet loss|stutter|freez|choppy|buffer|延迟|延遲|卡顿|卡頓|丢包|丟包",
    "no internet": r"no internet|limited (?:access|connect)|\bDHCP\b|no ip\b|ip address|dns|无法上网|無法上網|无internet",
    "AP not found / scan": r"(?:ap|ssid|network)s?\W+(?:\w+\W+){0,4}?(?:not (?:found|show|seen|listed|visible|display)|missing|disappear|lost)|(?:can ?not|can't|unable to|fail to|no)\W+(?:\w+\W+){0,3}?(?:scan|find|see|search|discover)|搜不到|搜索不到|扫描不到|掃不到",
    "high power / low DRIPS": r"(?:low|fail|poor|0 ?%|high|drop)\w*\W+(?:\w+\W+){0,3}?(?:drips|s0ix|residency)|(?:drips|residency|s0ix)\W+(?:\w+\W+){0,5}?(?:low|fail|block|drop|0 ?%|< ?\d|under|below)|power (?:consumption|drain)|battery (?:drain|life)|功耗|耗电|耗電",
    "system hang": r"\bhang\b|\bhung\b|\bhangs\b|\bfroze|stuck|no response|not respond|unrespons|black ?screen|黑屏|死机|當機|当机|卡死|卡住",
    "unexpected wake": r"(?:unexpected|auto|abnormal|unwanted|self|spurious)\w*\W+(?:\w+\W+){0,3}?wak|woken|wakes? (?:up )?(?:by itself|automatically|unexpect)|自动唤醒|自動喚醒",
    "wake fails": r"(?:can ?not|can't|unable to|fail(?:s|ed)?(?: to)?|not)\W+(?:\w+\W+){0,3}?(?:wake|resume|wol)\b|(?:wol|wake[- ]on[- ]\w+|wake)\W+(?:\w+\W+){0,5}?fail|无法唤醒|無法喚醒",
    "audio problem": r"(?:audio|sound|voice|music|mic(?:rophone)?)\W+(?:\w+\W+){0,6}?(?:no\b|lost|drop|noise|crack|distort|stutter|glitch|cut|pop|interrupt|mute|silen|fail|abnormal|intermittent|bad|poor|delay)|no (?:sound|audio)|杂音|雜音|断音|斷音|无声|無聲|爆音",
    "firmware assert": r"\bassert|fw (?:crash|error|hang)|firmware (?:crash|error|hang)|sysassert|\bTFD\b|queue (?:hang|stuck)|\bNMI\b|\bPLDR\b",
    "install fails": r"(?:install|uninstall|updat|upgrad)\w*\W+(?:\w+\W+){0,5}?(?:fail|error|hang|abort|not complete|roll(?:ed)? ?back)|(?:fail|can ?not|can't|unable)\w*\W+(?:\w+\W+){0,4}?(?:install|updat|upgrad)",
    "RF / power out of spec": r"(?:\bRF\b|\bOTA\b|\bTRP\b|\bTIS\b|\bEVM\b|sensitivity|tx power|flatness|\bRSSI\b|signal)\W+(?:\w+\W+){0,6}?(?:fail|low|weak|out of|exceed|over|lower|poor|abnormal|drop|worse)|信号弱|訊號弱|desense",
    "wrong setting / display": r"(?:wrong|incorrect|mismatch|not (?:match|display|show|correct|support)|greyed|grayed)\w*|显示错误|顯示錯誤|不显示",
    "app / UI error": r"\bapp\b\W+(?:\w+\W+){0,5}?(?:crash|not (?:open|launch|work)|can ?not|can't|fail|error)|UI (?:overlap|error|issue)|button|pop-?up|闪退|閃退",
    "test tool fails": r"(?:HLK|WHCK|WHQL|certif|compliance|CTS|WFA|logo)\W+(?:\w+\W+){0,8}?fail|fail\w*\W+(?:\w+\W+){0,6}?(?:HLK|WHCK|CTS|WFA)",
    "event log error": r"event ?(?:id|log|viewer)|\bWHEA\b|\bAER\b|pcie? error",
}
_SCENARIO_RES = {k: re.compile(v, re.I) for k, v in SCENARIOS.items()}
_SYMPTOM_RES = {k: re.compile(v, re.I) for k, v in SYMPTOMS.items()}


def _tags(table: dict, *texts: str) -> list[str]:
    """Names whose pattern is found, those in the earlier text first."""
    out: list[str] = []
    for text in texts:
        for name, rx in table.items():
            if name not in out and rx.search(text or ""):
                out.append(name)
    return out


def scenarios_of(*texts: str) -> list[str]:
    return _tags(_SCENARIO_RES, *texts)


def symptoms_of(*texts: str) -> list[str]:
    return _tags(_SYMPTOM_RES, *texts)


# ---------------------------------------------------------------------------
# text
# ---------------------------------------------------------------------------
# The IPS -> Jira sync appends the customer's account record (address,
# contact, e-mail) to the description. It says nothing about the failure, and
# personal data has no business in the database.
_ACCOUNT_LINE_RE = re.compile(
    r"^\W*(?:account_name|customer geo|customer sub geo|contact_email|contact_name|product_id|"
    r"product_name|queue name|account billing \w+(?: \w+)?|intel_support_owner|customer visible|"
    r"substatus)\s*:.*$", re.I | re.M)
_HTML_RE = re.compile(r"<[^>]{1,300}>")
_LINK_RE = re.compile(r"!?\[([^\]]*)\]\((?:https?|blob)[^)]*\)|https?://\S+")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_AI_HEAD_RE = re.compile(r"AI re-arranged information.*?-{10,}", re.S)


def plain_text(value: Any, limit: int = 4000) -> str:
    text = str(value or "")
    text = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</tr>", "\n", text, flags=re.I)
    text = html.unescape(_HTML_RE.sub(" ", text))
    text = _AI_HEAD_RE.sub(" ", text)
    text = _ACCOUNT_LINE_RE.sub("", text)
    text = _LINK_RE.sub(lambda m: m.group(1) or " ", text)
    text = _EMAIL_RE.sub("(e-mail)", text)
    text = re.sub(r"\\([*_\-\[\]().~`#>])", r"\1", text)
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\s*\n\s*(?:\n\s*)*", "\n", text).strip()
    return text[:limit]


_REF_RE = re.compile(r"(?<![\w-])(0[01]\d{6}|(?:WIFI|BT|CIE|WOT)-\d{3,7})(?![\w])")


def references_in(text: str, own: Iterable[str] = ()) -> list[str]:
    """Case and bug numbers an issue names itself ("same as ...")."""
    mine = set(own)
    return [r for r in dict.fromkeys(_REF_RE.findall(text or "")) if r not in mine]


def make_issue(*, key: str, source: str, subject: str, description: str = "", steps: str = "",
               platform_field: Any = "", card_field: Any = "", oem: Any = "", account: Any = "",
               odm: Any = "", model: Any = "", subcategory: str = "", project: str = "",
               os_name: Any = "", build: Any = "", frequency: Any = "", status: Any = "",
               resolution: Any = "", outcome: str = "", linked_key: Any = "",
               url: Any = "",
               created: Any = "", updated: Any = "") -> dict:
    """One row of the database, built the same way for every source."""
    subject = plain_text(subject, 400)
    description = plain_text(description)
    steps = plain_text(steps, 2000)
    linked = _clean(linked_key)
    return {
        "key": str(key), "source": source, "project": project,
        "customer": customer_of(oem), "account": _clean(account),
        "odm": next(iter(_split(odm)), ""), "model": _clean(model),
        "subject": subject, "description": description, "steps": steps,
        "platforms": platforms_of(platform_field, subject),
        "cards": cards_of(card_field, subject),
        "os": "; ".join(_split(os_name)), "build": _clean(build), "frequency": _clean(frequency),
        "radio": radio_of(subcategory, subject, project), "category": _clean(subcategory),
        # The title names the failure; the long text names everything around it.
        "scenarios": scenarios_of(subject) or scenarios_of(steps, description)[:4],
        "symptoms": symptoms_of(subject) or symptoms_of(description)[:3],
        "status": _clean(status), "resolution": _clean(resolution),
        "outcome": plain_text(outcome, 1500), "linked_key": linked,
        "url": _clean(url),
        "refs": references_in(f"{subject}\n{description}\n{steps}", (str(key), linked)),
        "created": str(created or "")[:19].replace("T", " "),
        "updated": str(updated or "")[:19].replace("T", " "),
    }
