"""Refresh the tools shipped with AVATAR (services/etl_parser/tools) from the shares.

Run this, then re-package AVATAR. versions.json records each share copy's signature and date, so
a decode knows whether a share has something newer (see tool_cache.ensure_tool).
"""
import datetime
import json
import os
import shutil
import sys

from tool_cache import MANIFEST_NAME, share_signature

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS_DIR = os.path.join(HERE, "tools")

# Keep in sync with ARTIFACTS_SHARE in wpp_ddd_parser.py.
ARTIFACTS_SHARE = "//infs089.iil.intel.com/HOME/rf/filters"

SOURCES = {
    "tracefmt.exe": os.path.join(ARTIFACTS_SHARE, "tracefmt.exe"),
    "TextAnalysisTool.NET.exe": os.path.join(ARTIFACTS_SHARE, "TextAnalysisTool.NET.exe"),
    "roi.tat": os.path.join(ARTIFACTS_SHARE, "roi.tat"),
}


def _newest_mtime(path: str) -> float:
    if os.path.isfile(path):
        return os.path.getmtime(path)
    return max(os.path.getmtime(os.path.join(r, f)) for r, _, fs in os.walk(path) for f in fs)


def main() -> int:
    os.makedirs(TOOLS_DIR, exist_ok=True)
    manifest = {}
    for name, src in SOURCES.items():
        if not os.path.exists(src):
            print(f"ERROR: {src} is not reachable", file=sys.stderr)
            return 1
        dst = os.path.join(TOOLS_DIR, name)
        if os.path.isdir(dst):
            shutil.rmtree(dst)
        if os.path.isdir(src):
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)
        modified = datetime.datetime.fromtimestamp(_newest_mtime(src)).isoformat(timespec="seconds")
        manifest[name] = {"signature": share_signature(src), "share_modified": modified, "source": src}
        print(f"{name}: share modified {modified}")

    with open(os.path.join(TOOLS_DIR, MANIFEST_NAME), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
