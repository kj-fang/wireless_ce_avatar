"""Convert the flat skills YAML files into agentskills.io skill directories.

One ``skills.yaml`` holding every skill becomes one directory per skill:

    <out>/<domain>/<skill-name>/
    ├── SKILL.md              frontmatter (name, description, metadata) + expert_rules body
    └── assets/
        └── filter.yaml       keywords / exclusive, the Avatar engine's own extension

The YAML body and the Markdown body are the same text; nothing is rewritten.
Keywords that the source file carried as ``# - "..."`` comments (the skill
editor's way of saying "disabled") become ``{text: ..., enabled: false}``
entries so the information survives without depending on comments.

Usage (from the repo root):

    python tools/convert_skills_to_agentskills.py                # all three domains -> ./skills
    python tools/convert_skills_to_agentskills.py --out /tmp/x   # elsewhere
    python tools/convert_skills_to_agentskills.py --source wifi=utils/skills.yaml
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from services.skill_editor.yaml_service import scan_disabled_comments  # noqa: E402

DEFAULT_SOURCES = {
    "wifi": REPO_ROOT / "utils" / "skills.yaml",
    "bt": REPO_ROOT / "utils" / "bt_skills.yaml",
    "linux": REPO_ROOT / "utils" / "linux_skills.yaml",
}

# agentskills.io: 1-64 chars, [a-z0-9-], no leading/trailing/double hyphen.
SPEC_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SPEC_NAME_MAX = 64
SPEC_DESCRIPTION_MAX = 1024


def to_spec_name(legacy_id: str) -> str:
    s = legacy_id.strip().lower()
    s = re.sub(r"[_\s]+", "-", s)
    s = re.sub(r"[^a-z0-9-]", "", s)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return s[:SPEC_NAME_MAX].rstrip("-")


def _as_list(value) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        value = [value]
    return [str(v) for v in value if str(v).strip()]


def _frontmatter(skill_name: str, description: str, metadata: dict) -> str:
    doc = {"name": skill_name, "description": description, "metadata": metadata}
    text = yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, width=10_000)
    return f"---\n{text}---\n"


def _filter_doc(keywords: list[str], disabled_keywords: list[str],
                exclusive: list[str], disabled_exclusive: list[str]) -> dict:
    def entries(active, disabled):
        out: list = list(active)
        out.extend({"text": v, "enabled": False} for v in disabled)
        return out

    doc = {"keywords": entries(keywords, disabled_keywords)}
    if exclusive or disabled_exclusive:
        doc["exclusive"] = entries(exclusive, disabled_exclusive)
    return doc


def convert_file(domain: str, source: Path, out_root: Path) -> list[dict]:
    text = source.read_text(encoding="utf-8")
    raw = yaml.safe_load(text)
    if not isinstance(raw, dict):
        raise ValueError(f"{source}: expected a mapping at top level")
    disabled = scan_disabled_comments(text)

    rows: list[dict] = []
    seen: set[str] = set()
    for legacy_id, val in raw.items():
        if not isinstance(val, dict):
            print(f"  skip {legacy_id}: not a mapping")
            continue

        name = to_spec_name(legacy_id)
        if not SPEC_NAME_RE.match(name):
            raise ValueError(f"{legacy_id!r} -> {name!r} is not a valid spec name")
        if name in seen:
            raise ValueError(f"{legacy_id!r} collides with another skill as {name!r}")
        seen.add(name)

        display_name = str(val.get("name") or legacy_id)
        description = str(val.get("description") or f"Analyse logs related to {display_name}.")
        warnings = []
        if len(description) > SPEC_DESCRIPTION_MAX:
            warnings.append(f"description is {len(description)} chars (spec max {SPEC_DESCRIPTION_MAX})")

        body = val.get("expert_rules")
        if isinstance(body, list):
            body = "\n\n".join(f"{i}. {str(r).strip()}" for i, r in enumerate(body, 1) if str(r).strip())
        body = (str(body) if body is not None else "").rstrip() + "\n"

        skill_dir = out_root / domain / name
        (skill_dir / "assets").mkdir(parents=True, exist_ok=True)

        metadata = {
            "avatar-domain": domain,
            "avatar-display-name": display_name,
            "avatar-legacy-id": legacy_id,
        }
        (skill_dir / "SKILL.md").write_text(
            _frontmatter(name, description, metadata) + "\n" + body, encoding="utf-8")

        d = disabled.get(legacy_id, {})
        filter_doc = _filter_doc(
            _as_list(val.get("keywords")), d.get("keywords", []),
            _as_list(val.get("exclusive")), d.get("exclusive", []),
        )
        (skill_dir / "assets" / "filter.yaml").write_text(
            yaml.safe_dump(filter_doc, allow_unicode=True, sort_keys=False, width=10_000),
            encoding="utf-8")

        rows.append({
            "domain": domain, "legacy_id": legacy_id, "name": name,
            "keywords": len(filter_doc["keywords"]),
            "disabled": len(d.get("keywords", [])) + len(d.get("exclusive", [])),
            "exclusive": len(filter_doc.get("exclusive", [])),
            "warnings": warnings,
        })
        flag = "  ⚠ " + "; ".join(warnings) if warnings else ""
        print(f"  {legacy_id:<45} -> {domain}/{name}{flag}")
    return rows


def write_index(out_root: Path, rows: list[dict]) -> None:
    lines = [
        "# Converted skills",
        "",
        "Generated by `tools/convert_skills_to_agentskills.py`. Layout follows",
        "https://agentskills.io/specification; `assets/filter.yaml` is the Avatar",
        "engine's own extension and is not read by other agents.",
        "",
        "| Domain | Legacy id | Skill name | Keywords | Disabled | Exclusive |",
        "|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(f"| {r['domain']} | `{r['legacy_id']}` | `{r['name']}` | "
                     f"{r['keywords']} | {r['disabled']} | {r['exclusive']} |")
    warned = [r for r in rows if r["warnings"]]
    if warned:
        lines += ["", "## Spec warnings", ""]
        lines += [f"- `{r['name']}`: {'; '.join(r['warnings'])}" for r in warned]
    (out_root / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", type=Path, default=REPO_ROOT / "skills",
                   help="output root (default: <repo>/skills)")
    p.add_argument("--source", action="append", metavar="DOMAIN=PATH",
                   help="override/add a source; repeatable. Default: wifi, bt, linux bundled YAMLs")
    args = p.parse_args(argv)

    sources = dict(DEFAULT_SOURCES)
    if args.source:
        sources = {}
        for item in args.source:
            domain, _, path = item.partition("=")
            if not path:
                p.error(f"--source expects DOMAIN=PATH, got {item!r}")
            sources[domain] = Path(path)

    rows: list[dict] = []
    for domain, path in sources.items():
        if not path.exists():
            print(f"skip {domain}: {path} not found")
            continue
        print(f"{domain}: {path}")
        rows.extend(convert_file(domain, path, args.out))

    write_index(args.out, rows)
    print(f"\n{len(rows)} skills written under {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
