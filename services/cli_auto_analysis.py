"""Headless, single-shot analysis driver for the `-s 001`/`002` (WiFi/BT) CLI flow.

See data/ADR-0002-cli-chatbot-headless-analysis-flow.md for the design this
implements: pick the right capture -> decode it if needed -> build the final
chatbot URL, in one pass, with no user clicks in between (unlike the manual
upload/SendTo flow, which stops on the download_result page for the user to
choose a file and click "Analyze").

Deliberately independent of services/handsfree/: this reuses the same
neutral building blocks Handsfree's own automated runner reuses
(`pick_etl_by_ai_time`, `decode_wifi_etl`, the BT CLI decoder), not any of
Handsfree's own code.
"""
from __future__ import annotations

import datetime
import json
import os
from typing import Optional
from urllib.parse import urlencode

from flask import url_for

from blueprints.log_parser.log_parser_routes import _parse_path_timestamp
from configs.global_configs import app_config
from services.etl_parser.bt_parser import bt_decode_via_cli
from services.sleepstudy_pipeline import decode_wifi_etl
from utils import attachment_decompose
from utils.issue_time_ai import pick_etl_by_ai_time


def _is_archive(path: str) -> bool:
    return path.lower().endswith(('.zip', '.7z', '.rar'))


def _newest(paths: list) -> Optional[str]:
    """Pick the path whose folder timestamp is latest; same rule the existing
    AI-pick fallback and Handsfree's own BT picker both use, just
    reimplemented here so this module doesn't import from services/handsfree/."""
    if not paths:
        return None
    timed = [(p, _parse_path_timestamp(p)) for p in paths]
    timed = [(p, ts) for p, ts in timed if ts is not None]
    if timed:
        return max(timed, key=lambda item: item[1])[0]
    return sorted(paths)[-1]


def _pick(paths: list, dict_key: str, issue_time: Optional[str]) -> Optional[str]:
    """Best-matching capture for the given service: closest-to-issue_time via
    pick_etl_by_ai_time when an issue time was given and it finds a match;
    newest-by-folder-timestamp otherwise."""
    if not paths:
        return None
    if len(paths) == 1:
        return paths[0]
    if issue_time:
        picked = pick_etl_by_ai_time({dict_key: {'cli': paths}}, issue_time)
        if picked:
            return picked
    return _newest(paths)


def run_cli_analysis(service: str, file_path: str, *,
                      question: Optional[str] = None,
                      issue_time: Optional[str] = None,
                      dest: Optional[str] = None) -> str:
    """Drive one automatic WiFi/BT analysis turn from a CLI-supplied file.

    service: 'wifi' or 'bt' (already resolved from -s's value/alias).
    file_path: the -f path — an archive (.zip/.7z/.rar), an already-decoded
               single file (.log/.hci.txt), or a raw single ETL capture.
    question: -q's value; becomes the auto_run page's `question` URL param
              (frontend wiring for auto-send is a separate, later step).
    issue_time: -t's value; becomes the auto_run page's `issue_time` URL
                param, which the chatbot frontend already reads.
    dest: -d's value; not used here yet (the md/json export happens after
          the one /chat call completes, in a later step).

    Returns the final chatbot URL (log_chatbot.index/bt_chatbot.index with
    auto_run=analyze_all&issue_time=...&question=...).
    Raises ValueError when no matching capture is found or decode fails.
    """
    is_bt = service == 'bt'
    source_dir = os.path.dirname(file_path) or os.getcwd()

    if _is_archive(file_path):
        wifi_files, ddd_files, _evt_files, bt_files, _fw_files = attachment_decompose.process_single_zip(
            file_path, source_dir, already_downloaded=False)
        if is_bt:
            picked = _pick(bt_files, 'bt_dict', issue_time)
        else:
            picked = _pick(ddd_files + wifi_files, 'wifi_dict', issue_time)
        if not picked:
            raise ValueError(
                f"No {'BT' if is_bt else 'Wi-Fi'} capture found in {file_path}.")
    else:
        picked = file_path

    if is_bt:
        if picked.lower().endswith('.hci.txt'):
            decoded_log = picked
        else:
            decoded_log = bt_decode_via_cli(os.path.dirname(picked) or source_dir, picked)
            if not decoded_log:
                raise ValueError(f'BT HCI decode failed for: {picked}')
        endpoint = 'bt_chatbot.index'
    else:
        if picked.lower().endswith('.log'):
            decoded_log = picked
        else:
            decoded_log, decode_error = decode_wifi_etl(picked)
            if not decoded_log:
                raise ValueError(decode_error or f'Wi-Fi ETL decode failed for: {picked}')
        endpoint = 'log_chatbot.index'

    # Same signal the manual .log/.hci.txt branches in _process_local_analysis
    # use to pre-fill the chatbot page's log path on load.
    app_config.last_analyzed_log_path = decoded_log

    params = {'auto_run': 'analyze_all'}
    if issue_time:
        params['issue_time'] = issue_time
    if question:
        params['question'] = question
    return url_for(endpoint) + '?' + urlencode(params)


def export_result(dest: str, result: dict) -> None:
    """Write a /chat turn's result dict to `dest` as .md (markdown_summary)
    and .json (the full dict) -- the -d side of the -s 001/002 CLI flow.

    Best-effort: creates `dest` if missing. Raises on failure; the caller
    (chatbot_routes.py's run_chat_with_tools) is expected to log and swallow
    so an export glitch never breaks the chat turn that already succeeded.
    """
    os.makedirs(dest, exist_ok=True)
    stem = 'analysis_result_' + datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    markdown_summary = result.get('markdown_summary') or result.get('root_cause_summary') or ''
    with open(os.path.join(dest, stem + '.md'), 'w', encoding='utf-8') as f:
        f.write(markdown_summary)
    with open(os.path.join(dest, stem + '.json'), 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

