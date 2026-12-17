"""
Where the issue database gets its issues from. Read-only on both sides.

IPS   - Snowflake, the same account and connection the case pipeline uses.
Jira  - the REST search of the Jira site, with a personal API token kept in
        "jira_login.json" next to the database:
            {"site": "https://<site>.atlassian.net", "user": "<e-mail>", "token": "<API token>"}
        Without that file the Jira part is skipped and says so. A search
        result saved as JSON can be loaded instead (read_jira_export).

Jira holds thousands of bugs from Intel's own validation. Only the ones marked
"Customer Found" are read: the warning is about what customers run into.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, Optional

from .facts import make_issue

HISTORY_DAYS = 365
OVERLAP_DAYS = 2          # Snowflake's copy of IPS runs hours behind; re-read a little

_IPS = "SALES_MARKETING.SALES_SUPPORT_PREMIER_ANALYSIS"
_WIRELESS = "(f.PRODUCT_NM ILIKE '%wireless%' OR f.PRODUCT_NM ILIKE '%wi-fi%')"
_IPS_COLUMNS = ("CASE_NBR", "SUBJECT_TXT", "ISS_CASE_DESCRIPTION_DSC", "ENV_DETAIL_DSC",
                "CORE_ISSUE_SUBCATEGORY_EXTERNAL_TXT", "ACCOUNT_NM", "END_CUSTOMER_NM",
                "PRODUCT_NM", "BACKEND_ID", "STATUS_TXT", "CASE_CLOSURE_TXT",
                "CASE_CREATED_DTM", "LAST_MODIFIED_DTM", "CASE_URL_NM")


def _iso(value) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S") if hasattr(value, "strftime") else str(value or "")


# ---------------------------------------------------------------------------
# IPS
# ---------------------------------------------------------------------------
def _query(sql: str) -> list:
    from configs.global_configs import app_config
    from services.snowflake_service import snowflake_query
    return snowflake_query(app_config.key.snowflake_passwd, sql, "SALES_SUPPORT_PREMIER_ANALYSIS")


def ips_sql(where: str) -> tuple[str, str]:
    """(cases, their last comments). Cases marked as restricted secret are
    left out: a warning shows one customer's case to another case's owner."""
    scope = f"{where} AND COALESCE(f.RESTRICTED_SECRET_CONTENT_IND::VARCHAR, 'false') <> 'true'"
    cases = (f"SELECT {', '.join('f.' + c for c in _IPS_COLUMNS)} FROM {_IPS}.FACT_CASE f "
             f"WHERE {scope}")
    comments = (
        "SELECT f.CASE_NBR, LEFT(c.CORE_IPS_CASE_COMMENT_TXT, 700) "
        f"FROM {_IPS}.DIM_CORE_IPS_CASE_COMMENTS c "
        f"JOIN {_IPS}.FACT_CASE f ON f.CASE_ID = c.CORE_IPS_CASE_ID "
        f"WHERE {scope} AND c.CORE_IPS_CASE_COMMENT_TXT NOT ILIKE 'New Case Attachment%' "
        "QUALIFY ROW_NUMBER() OVER (PARTITION BY f.CASE_NBR ORDER BY c.CORE_IPS_CREATED_DTM DESC) <= 3 "
        "ORDER BY f.CASE_NBR, c.CORE_IPS_CREATED_DTM DESC")
    return cases, comments


def ips_issue(row: dict, comments: Iterable[str] = ()) -> dict:
    from utils.case_utils import parse_html_table
    env = parse_html_table(row.get("ENV_DETAIL_DSC") or "")

    def env_value(*names: str) -> str:
        for name in names:
            for k, v in env.items():
                if k.startswith(name) and v:
                    return v
        return ""

    return make_issue(
        key=str(row["CASE_NBR"]), source="ips",
        subject=row.get("SUBJECT_TXT"), description=row.get("ISS_CASE_DESCRIPTION_DSC"),
        steps=env_value("Steps to reproduce"),
        platform_field=env_value("Platforms", "Target Processor Details", "Target Processor"),
        card_field=env_value("Tested Hardware") or row.get("PRODUCT_NM"),
        oem=env_value("OEM") or row.get("END_CUSTOMER_NM"), account=row.get("ACCOUNT_NM"),
        odm=env_value("ODM"), model=env_value("Computer Model"),
        subcategory=row.get("CORE_ISSUE_SUBCATEGORY_EXTERNAL_TXT") or "",
        os_name=env_value("Operating System", "OS"),
        build=env_value("Found In Build", "Driver/FW Version"), frequency=env_value("Frequency"),
        status=row.get("STATUS_TXT"), resolution=row.get("CASE_CLOSURE_TXT"),
        outcome="\n---\n".join(dict.fromkeys(str(c or "").strip() for c in comments if c)),
        linked_key=row.get("BACKEND_ID"), url=row.get("CASE_URL_NM"),
        created=_iso(row.get("CASE_CREATED_DTM")), updated=_iso(row.get("LAST_MODIFIED_DTM")))


def _ips_issues(where: str, query=_query) -> list[dict]:
    cases_sql, comments_sql = ips_sql(where)
    rows = [dict(zip(_IPS_COLUMNS, r)) for r in query(cases_sql)]
    if not rows:
        return []
    comments: dict[str, list] = {}
    for nbr, text in query(comments_sql):
        comments.setdefault(str(nbr), []).append(text)
    return [ips_issue(r, comments.get(str(r["CASE_NBR"]), ())) for r in rows
            if not is_test_record(r["SUBJECT_TXT"])]


def read_ips(since: Optional[datetime], query=_query) -> list[dict]:
    """Wireless cases changed since then; None = a year of history."""
    if since is None:
        start = datetime.now() - timedelta(days=HISTORY_DAYS)
        return _ips_issues(f"{_WIRELESS} AND f.CASE_CREATED_DTM >= '{start:%Y-%m-%d}'", query)
    return _ips_issues(f"{_WIRELESS} AND f.LAST_MODIFIED_DTM >= '{since:%Y-%m-%d %H:%M:%S}'", query)


def read_ips_case(case_nbr: str, query=_query) -> Optional[dict]:
    """One case, whatever its product; None when Snowflake does not have it
    yet (or it is restricted)."""
    nbr = str(case_nbr).strip()
    if not nbr.isdigit():
        return None
    got = _ips_issues(f"f.CASE_NBR = '{nbr}'", query)
    return got[0] if got else None


# ---------------------------------------------------------------------------
# Jira
# ---------------------------------------------------------------------------
_JIRA_SCOPE = 'issuetype = Bug AND "Found by" = "Customer Found" AND project in (WIFI, BT, CIE, WOT)'
JIRA_PROJECTS = ("WIFI", "BT", "CIE", "WOT")
# our name -> (field id in the REST answer, field name in an exported search)
_JIRA_CUSTOM = {
    "card": ("customfield_10254", "Tested Hardware"),
    "platform": ("customfield_10236", "Platform/s"),
    "os": ("customfield_10234", "Operating System/s"),
    "build": ("customfield_10233", "Found in build"),
    "customer": ("customfield_10324", "Customer Name"),
    "model": ("customfield_10244", "Customer Project Name"),
    "odm": ("customfield_10243", "Original Design Manufacturer"),
    "root_cause": ("customfield_10240", "Root Cause"),
    "last_comment": ("customfield_10252", "Last Comment"),
}
_JIRA_FIELDS = ["summary", "description", "status", "resolution", "created", "updated", "project",
                "issuelinks"] + [fid for fid, _ in _JIRA_CUSTOM.values()]


# The IPS -> Jira sync writes the customer's account name into the description.
_ACCOUNT_RE = re.compile(r"^\W*account_name:\s*(.+?)\s*$", re.M)
# Records made to test the two systems, not issues.
_TEST_RECORD_RE = re.compile(r"please ignore|^\W*test jira|to wifi jira test", re.I)


def is_test_record(subject) -> bool:
    return bool(_TEST_RECORD_RE.search(str(subject or "")))


# What Jira's own text format adds around the words in a REST answer.
_MARKUP = ((re.compile(r"\[~accountid:[^\]\n]*\]"), "@someone"),
           (re.compile(r"!([^!|\s][^!|\n]*\.(?:png|jpe?g|gif|bmp))(?:\|[^!\n]*)?!", re.I), r"[image \1]"),
           (re.compile(r"\{(?:color|code|noformat|quote|panel)(?::[^}\n]*)?\}", re.I), ""))


def _plain(text) -> str:
    text = str(text or "")
    for pattern, put in _MARKUP:
        text = pattern.sub(put, text)
    return text


class JiraNotConfigured(RuntimeError):
    """No usable jira_login.json on this machine."""


def _names(value):
    """Select fields answer {"value": ...} or a list of them."""
    if isinstance(value, list):
        return [_names(v) for v in value]
    if isinstance(value, dict):
        return value.get("value") or value.get("name") or ""
    return value or ""


def jira_issue(node: dict, site: str = "") -> dict:
    """One issue of a search answer: the REST form (custom fields by id) or
    the exported form (custom fields by name under "customFields")."""
    f = node.get("fields") or {}
    named = f.get("customFields") or {}

    def custom(what: str):
        fid, name = _JIRA_CUSTOM[what]
        return _names(f[fid] if fid in f else (named.get(name) or {}).get("value"))

    key = node["key"]
    project = key.split("-")[0]
    outcome = [_plain(custom("root_cause")).strip(), _plain(custom("last_comment")).strip()]
    if outcome[0].strip(" .") and len(outcome[0]) > 3:
        outcome[0] = "Root cause: " + outcome[0]
    else:
        outcome[0] = ""
    if outcome[1].startswith("The Bug was Created with the following configuration"):
        outcome[1] = ""
    account = _ACCOUNT_RE.search(str(f.get("description") or ""))
    return make_issue(
        key=key, source="jira", project=project, subject=f.get("summary"),
        description=_plain(f.get("description")), platform_field=custom("platform"),
        card_field=custom("card"), oem=custom("customer"),
        account=account.group(1) if account else "", odm=custom("odm"), model=custom("model"),
        os_name=custom("os"), build=custom("build"), status=_names(f.get("status")),
        resolution=_names(f.get("resolution")), outcome="\n---\n".join(o for o in outcome if o),
        url=node.get("webUrl") or (f"{site.rstrip('/')}/browse/{key}" if site else ""),
        created=f.get("created"), updated=f.get("updated"))


def read_jira_export(paths: Iterable[Path]) -> list[dict]:
    """Issues of saved search answers ({"issues": {"nodes": [...]}} or the
    REST form {"issues": [...]}), one per key."""
    out: dict[str, dict] = {}
    for path in paths:
        data = json.loads(Path(path).read_text(encoding="utf-8"))["issues"]
        for node in (data["nodes"] if isinstance(data, dict) else data):
            if (node["key"].split("-")[0] in JIRA_PROJECTS
                    and not is_test_record(node["fields"].get("summary"))):
                out[node["key"]] = jira_issue(node)
    return list(out.values())


def jira_login(folder: Path) -> dict:
    path = Path(folder) / "jira_login.json"
    try:
        login = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise JiraNotConfigured(f"no {path.name} in {folder}") from None
    except ValueError as e:
        raise JiraNotConfigured(f"{path} is not valid JSON: {e}") from None
    missing = [k for k in ("site", "user", "token") if not str(login.get(k) or "").strip()]
    if missing:
        raise JiraNotConfigured(f"{path} has no {', '.join(missing)}")
    if not str(login["site"]).startswith("https://"):
        raise JiraNotConfigured(f"{path}: site must start with https://")
    return login


def read_jira(since: Optional[datetime], folder: Path, post=None) -> list[dict]:
    login = jira_login(folder)
    if post is None:
        import requests
        post = requests.post
    when = (f'created >= "{datetime.now() - timedelta(days=HISTORY_DAYS):%Y-%m-%d}"' if since is None
            else f'updated >= "{since:%Y-%m-%d %H:%M}"')
    out, token = [], None
    while True:
        body = {"jql": f"{_JIRA_SCOPE} AND {when} ORDER BY created ASC", "maxResults": 100,
                "fields": _JIRA_FIELDS}
        if token:
            body["nextPageToken"] = token
        # API version 2 answers long texts as text; version 3 as a JSON tree.
        resp = post(login["site"].rstrip("/") + "/rest/api/2/search/jql", json=body, timeout=60,
                    auth=(login["user"], login["token"]), headers={"Accept": "application/json"})
        if resp.status_code != 200:
            raise RuntimeError(f"Jira answered {resp.status_code}: {resp.text[:200]}")
        page = resp.json()
        out += [jira_issue(n, login["site"]) for n in page.get("issues") or []
                if not is_test_record(n["fields"].get("summary"))]
        token = page.get("nextPageToken")
        if not token or page.get("isLast"):
            return out
