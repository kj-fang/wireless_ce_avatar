from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass


CATEGORY_SKILLS = {
    "connectivity": {
        "wifi": ("connection_flow", "assert_code_analysis"),
        "bt": ("BREDR_and_LE_create_Connection", "Bluetooth_Connection_Lifecycle_Analysis"),
    },
    "disconnection": {
        "wifi": ("disconnection_analysis", "assert_code_analysis"),
        "bt": ("Bluetooth_device_abnormal_disconnected", "Bluetooth_Connection_Lifecycle_Analysis"),
    },
    "roaming": {"wifi": ("Roaming_Analysis",)},
    "resume": {"wifi": ("resume_connection_setup_time_analysis",)},
    "p2p": {"wifi": ("wfd_p2p_flow", "P2P_PIE_Supported_Channel_Query")},
    "softap": {"wifi": ("SoftAP_flow", "softap_supported_channels")},
    "regulatory": {"wifi": (
        "regulatory_country_code_determination", "bios_dsm_configuration",
        "softap_supported_channels", "P2P_PIE_Supported_Channel_Query",
    )},
    "platform_configuration": {"wifi": (
        "bios_dsm_configuration", "bios_GLAI", "TAS Settings Check", "PPAG Settings Check",
    ), "bt": ("Bluetooth_BIOS_DSM",)},
    "crash_or_assert": {
        "wifi": ("assert_code_analysis",),
        "bt": ("Bluetooth_device_YB_Lost",),
    },
    "oem_tools": {"wifi": ("OEM Tool DRTU Check", "OEM Tool CITU Check")},
    "wifi_sensing": {"wifi": ("WiFi_Sensing_Proximity_Proxy_Init_and_Status",)},
    "page_scan": {"bt": ("Bluetooth_Page_Scan_Analysis",)},
    "recovery": {"bt": ("Bluetooth_PLDR",)},
    "audio": {"bt": ("Bluetooth_Audio",)},
}

CATEGORY_DESCRIPTIONS = {
    "connectivity": "Wi-Fi association or Bluetooth connection establishment and lifecycle, when no narrower category fits.",
    "disconnection": "An established Wi-Fi or Bluetooth connection unexpectedly drops or is rejected.",
    "roaming": "Wi-Fi client transitions between access points, including roam trigger, candidate selection, and outcome.",
    "resume": "Wi-Fi connection setup or recovery timing after system resume or wake.",
    "p2p": "Wi-Fi Direct / Miracast discovery, negotiation, group-owner/client, or P2P channel behavior.",
    "softap": "SoftAP or hotspot start, client association, and supported-channel behavior.",
    "regulatory": "Country/regulatory policy or channel-allowance decisions, including BIOS/DSM inputs.",
    "platform_configuration": "Platform BIOS, DSM, ACPI, TAS, PPAG, or GLAI configuration affecting wireless behavior.",
    "crash_or_assert": "Driver or firmware crash, assert, fatal error, or yellow-bang failure evidence.",
    "oem_tools": "Failures or configuration checks specific to OEM DRTU or CITU tools.",
    "wifi_sensing": "Wi-Fi sensing proximity-proxy initialization, configuration, or status transitions.",
    "page_scan": "Bluetooth BR/EDR page-scan settings, discoverability, connectability, or incoming reconnect readiness.",
    "recovery": "Bluetooth platform-level error recovery or PLDR behavior.",
    "audio": "Bluetooth audio, audio offload, or platform audio configuration behavior.",
}


@dataclass(frozen=True)
class SkillFilter:
    category_ids: tuple[str, ...]
    skill_id: str
    keywords: tuple[str, ...]
    exclusive: tuple[str, ...]
    fingerprint: str


def _read(skill, name: str, default=""):
    if isinstance(skill, dict):
        return skill.get(name, default)
    return getattr(skill, name, default)


def resolve_skill_filters(categories: list[str], domain: str, skills: dict) -> list[SkillFilter]:
    if domain not in {"wifi", "bt"}:
        raise ValueError(f"unsupported log domain: {domain}")
    if not categories:
        raise ValueError("a log request requires at least one category")

    selected: dict[str, set[str]] = {}
    for category in categories:
        if category not in CATEGORY_SKILLS:
            raise ValueError(f"unsupported log category: {category}")
        skill_ids = CATEGORY_SKILLS[category].get(domain)
        if not skill_ids:
            raise ValueError(f"category {category} is unsupported for {domain} logs")
        for skill_id in skill_ids:
            selected.setdefault(skill_id, set()).add(category)

    filters = []
    for skill_id, category_ids in selected.items():
        skill = skills.get(skill_id)
        if skill is None:
            raise ValueError(f"mapped runtime skill is unavailable: {skill_id}")
        keywords = tuple(str(value).strip() for value in (_read(skill, "keywords", []) or []) if str(value).strip())
        if not keywords:
            raise ValueError(f"mapped runtime skill has no keywords: {skill_id}")
        exclusive = tuple(str(value).strip() for value in (_read(skill, "exclusive", []) or []) if str(value).strip())
        fingerprint_data = {
            "skill_id": skill_id,
            "name": str(_read(skill, "name")),
            "description": str(_read(skill, "description")),
            "keywords": keywords,
            "exclusive": exclusive,
            "expert_rules": str(_read(skill, "expert_rules")),
        }
        fingerprint = hashlib.sha256(json.dumps(
            fingerprint_data, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")).hexdigest()
        filters.append(SkillFilter(tuple(sorted(category_ids)), skill_id, keywords, exclusive, fingerprint))
    return filters


def available_categories(domain: str, skills: dict | None = None) -> tuple[str, ...]:
    if domain not in {"wifi", "bt"}:
        return ()
    available = []
    for category, domains in CATEGORY_SKILLS.items():
        skill_ids = domains.get(domain, ())
        if skill_ids and (skills is None or all(
            skills.get(skill_id) is not None
            and any(str(value).strip() for value in (_read(skills[skill_id], "keywords", []) or []))
            for skill_id in skill_ids
        )):
            available.append(category)
    return tuple(available)


def describe_categories(categories: tuple[str, ...] | list[str], domain: str,
                        skills: dict | None = None) -> list[dict]:
    details = []
    for category in categories:
        skill_ids = CATEGORY_SKILLS.get(category, {}).get(domain, ())
        if not skill_ids:
            continue
        skill_details = []
        for skill_id in skill_ids:
            skill = skills.get(skill_id) if skills is not None else None
            skill_details.append({
                "skill_id": skill_id,
                "name": str(_read(skill, "name", skill_id))[:120],
                "description": str(_read(skill, "description", ""))[:400],
            })
        details.append({
            "category_id": category,
            "description": CATEGORY_DESCRIPTIONS[category],
            "mapped_skills": skill_details,
        })
    return details


def compile_keyword(keyword: str) -> re.Pattern:
    """Compile a case-insensitive substring pattern where '*' is the only wildcard."""
    expression = ".*".join(re.escape(part) for part in str(keyword).split("*"))
    return re.compile(expression, re.IGNORECASE | re.DOTALL)