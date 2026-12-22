from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, Response, jsonify, render_template, request, stream_with_context
from werkzeug.serving import make_server

from .investigation_store import InvestigationStore


REPLAY_STEP_DELAY_S = 0.6     # pace between replayed steps so the robots visibly "play", not flash


def create_app() -> Flask:
    root = Path(__file__).resolve().parents[2]
    app = Flask(__name__, template_folder=str(root / "templates"), static_folder=str(root / "static"))
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
    token = secrets.token_urlsafe(32)

    @app.before_request
    def local_host_only():
        if urlsplit(request.host_url).hostname not in {"127.0.0.1", "localhost"}:
            return jsonify(error="Local demo access only"), 403
        return None

    @app.after_request
    def private_response(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    @app.get("/")
    def index():
        return render_template("investigation_demo.html", demo_token=token)

    @app.post("/replay")
    def replay():
        """Play back a case Handsfree already ran in the background (AVATAR_INVESTIGATION_PARALLEL=1):
        reads the saved step events and final state from disk and streams them in the same shape as
        /run, so the robots show what already happened. Never runs a model and never changes anything."""
        origin = request.headers.get("Origin")
        if (origin and (origin == "null" or urlsplit(origin).netloc.casefold() != request.host.casefold())):
            return jsonify(error="Cross-origin request refused"), 403
        if not secrets.compare_digest(request.headers.get("X-Demo-Token", ""), token):
            return jsonify(error="Reload this page before running"), 403
        data = request.get_json(silent=True)
        case_nbr = str((data or {}).get("case_nbr") or "").strip()
        if not case_nbr or not re.fullmatch(r"[A-Za-z0-9]+", case_nbr):
            return jsonify(error="Enter a case number (letters and digits only)"), 400
        from . import investigation_parallel
        inv_root = investigation_parallel.investigation_root(os.environ)
        selection = investigation_parallel.read_selection(inv_root, case_nbr)
        if selection:
            inv_root = investigation_parallel.selection_root(inv_root, case_nbr, selection)
        state = InvestigationStore(inv_root).load(case_nbr)
        if state is None:
            detail = (" No selected-range run has finished yet." if selection else "")
            return jsonify(error=f"No saved investigation state for case {case_nbr}.{detail} Run it from Handsfree "
                                 "first with AVATAR_INVESTIGATION_PARALLEL=1."), 404
        events, result = investigation_parallel.load_replay(inv_root, case_nbr)
        failure = investigation_parallel.replay_error(inv_root, case_nbr) if result is None else ""
        if result is None:
            result = {
                "mode": "PARALLEL_REPLAY", "selected_route": state.route, "final_route": state.route,
                "events": [state.status], "state": state.model_dump(mode="json"),
                "reviewer_draft": (state.review_draft.body if state.review_draft else
                                   "No step log was saved for this run; showing the saved case state only."),
                "review_required": bool(state.review_draft and state.review_draft.review_required),
            }
        if not events and not failure:
            events = [{"role": "ORCHESTRATOR", "phase": "completed",
                       "message": "No step-by-step log was saved for this run; showing the final state only.",
                       "state": state.status, "round": state.current_round}]

        def generate():
            newline = "\n"
            yield json.dumps({"type": "progress", "role": "SYSTEM", "phase": "started",
                              "message": f"Replaying the saved run for case {case_nbr}"},
                             ensure_ascii=False) + newline
            for event in events:
                yield json.dumps({"type": "progress", **event}, ensure_ascii=False) + newline
                time.sleep(REPLAY_STEP_DELAY_S)
            if failure:
                yield json.dumps({"type": "error", "message": "The saved run for this case stopped without a "
                                  f"result: {failure}"}, ensure_ascii=False) + newline
                yield json.dumps({"type": "end"}) + newline
                return
            yield json.dumps({"type": "result", "result": result}, ensure_ascii=False) + newline
            yield json.dumps({"type": "end"}) + newline

        return Response(stream_with_context(generate()), mimetype="application/x-ndjson",
                        headers={"X-Accel-Buffering": "no"})

    @app.route("/selection", methods=["GET", "POST"])
    def selection():
        origin = request.headers.get("Origin")
        if origin and (origin == "null" or urlsplit(origin).netloc.casefold() != request.host.casefold()):
            return jsonify(error="Cross-origin request refused"), 403
        if not secrets.compare_digest(request.headers.get("X-Demo-Token", ""), token):
            return jsonify(error="Reload this page before running"), 403
        data = request.args if request.method == "GET" else (request.get_json(silent=True) or {})
        case_nbr = str(data.get("case_nbr") or "").strip()
        if not case_nbr or not re.fullmatch(r"[A-Za-z0-9]+", case_nbr):
            return jsonify(error="Enter a case number (letters and digits only)"), 400
        from . import investigation_parallel
        root = investigation_parallel.investigation_root(os.environ)
        if request.method == "GET":
            saved = investigation_parallel.read_selection(root, case_nbr)
            return jsonify(start=saved.get("start", ""), end=saved.get("end", ""))
        from .investigation_logsource import parse_stamp
        start = str(data.get("start") or "").strip()
        end = str(data.get("end") or "").strip()
        start_stamp = parse_stamp(start) if start and len(start) <= 40 else None
        end_stamp = parse_stamp(end) if end and len(end) <= 40 else None
        if (start and start_stamp is None) or (end and end_stamp is None) or (end and not start):
            return jsonify(error="Enter a start time and an optional end time, in UTC or with a timezone offset."), 400
        if start_stamp and end_stamp and end_stamp < start_stamp:
            return jsonify(error="End time must not precede start time."), 400
        outcome = investigation_parallel.set_selection(
            root, case_nbr, start_stamp.strftime("%Y-%m-%dT%H:%M:%S") if start_stamp else "",
            end_stamp.strftime("%Y-%m-%dT%H:%M:%S") if end_stamp else "")
        if outcome["busy"]:
            return jsonify(error=f"Case {case_nbr} is running right now; try again when it has finished."), 409
        return jsonify(outcome)

    @app.post("/purge")
    def purge():
        """Test aid: forget one case's saved investigation (state, claim, step log) so it can be run again from
        scratch. The optional `since` is the time after which comments count as new on that rerun."""
        origin = request.headers.get("Origin")
        if (origin and (origin == "null" or urlsplit(origin).netloc.casefold() != request.host.casefold())):
            return jsonify(error="Cross-origin request refused"), 403
        if not secrets.compare_digest(request.headers.get("X-Demo-Token", ""), token):
            return jsonify(error="Reload this page before running"), 403
        data = request.get_json(silent=True) or {}
        case_nbr = str(data.get("case_nbr") or "").strip()
        since = str(data.get("since") or "").strip()
        if not case_nbr or not re.fullmatch(r"[A-Za-z0-9]+", case_nbr):
            return jsonify(error="Enter a case number (letters and digits only)"), 400
        from .investigation_logsource import parse_stamp
        stamp = parse_stamp(since) if since and len(since) <= 40 else None
        if since and stamp is None:
            return jsonify(error="Write the time like 2026-12-14T09:05:00 (UTC, as IPS stores comment times) "
                                 "or with an offset like 2026-12-14T17:05:00+08:00"), 400
        since = stamp.strftime("%Y-%m-%dT%H:%M:%S") if stamp else ""     # an offset is moved to UTC, never trimmed
        from . import investigation_parallel
        outcome = investigation_parallel.purge_case(investigation_parallel.investigation_root(os.environ),
                                                    case_nbr, since)
        if outcome["busy"]:
            return jsonify(error=f"Case {case_nbr} is running right now; try again when it has finished."), 409
        return jsonify(outcome)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Local multi-agent demonstration page")
    parser.add_argument("--port", type=int, default=5089)
    args = parser.parse_args()
    app = create_app()
    for port in range(args.port, min(args.port + 10, 65536)):
        try:
            server = make_server("127.0.0.1", port, app, threaded=True)
        except (OSError, SystemExit):
            continue
        print(f"Multi-Agent Demo: http://127.0.0.1:{port}", flush=True)
        server.serve_forever()
        return
    raise SystemExit("No available demo port; choose --port with a free port number")


if __name__ == "__main__":
    main()