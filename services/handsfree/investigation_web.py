from __future__ import annotations

import argparse
import json
import os
import queue
import re
import secrets
import tempfile
import threading
import time
import weakref
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, Response, jsonify, render_template, request, stream_with_context
from werkzeug.serving import make_server

from .investigation_demo import run_manual_question
from .investigation_store import InvestigationStore


class DemoDisconnected(Exception):
    pass


REPLAY_STEP_DELAY_S = 0.6     # pace between replayed steps so the robots visibly "play", not flash


def create_app(*, llm_factory=None, runner=run_manual_question) -> Flask:
    root = Path(__file__).resolve().parents[2]
    app = Flask(__name__, template_folder=str(root / "templates"), static_folder=str(root / "static"))
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
    token = secrets.token_urlsafe(32)
    gate = threading.Lock()
    llm_cache = []
    # The demo keeps its one case between runs so a new customer comment can continue it.
    session = tempfile.TemporaryDirectory(prefix="beacon_flow_demo_")
    weakref.finalize(app, session.cleanup)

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

    @app.post("/run")
    def run():
        origin = request.headers.get("Origin")
        if (origin and (origin == "null" or urlsplit(origin).netloc.casefold() != request.host.casefold())):
            return jsonify(error="Cross-origin request refused"), 403
        if not secrets.compare_digest(request.headers.get("X-Demo-Token", ""), token):
            return jsonify(error="Reload this page before running"), 403
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="A JSON input object is required"), 400
        comment = data.get("comment")
        history = data.get("history", [])
        description = data.get("description", "")
        log_text = data.get("log_text", "")
        log_domain = data.get("log_domain", "wifi")
        resume = data.get("resume", False)
        if (not isinstance(comment, str) or not 1 <= len(comment.strip()) <= 4000
                or not isinstance(description, str) or len(description) > 16000
            or not isinstance(log_text, str) or len(log_text) > 100_000
            or not isinstance(log_domain, str) or log_domain not in {"wifi", "bt"}
                or not isinstance(resume, bool)
                or not isinstance(history, list) or len(history) > 20
                or any(not isinstance(item, str) or not item.strip() or len(item) > 4000 for item in history)):
            return jsonify(error="Check the comment, description and history lengths"), 400
        if not gate.acquire(blocking=False):
            return jsonify(error="A demo run is already active. Wait for it to finish."), 409
        messages = queue.Queue(maxsize=256)
        disconnected = threading.Event()

        def emit(event):
            if disconnected.is_set():
                raise DemoDisconnected()
            try:
                messages.put(event, timeout=1)
            except queue.Full as error:
                raise DemoDisconnected() from error

        def worker():
            try:
                emit({"type": "progress", "role": "SYSTEM", "phase": "started",
                      "message": "Connecting to the configured model service"})
                if not llm_cache:
                    if llm_factory is None:
                        from services.ace.cli import _build_llm
                        llm_cache.append(_build_llm(None))
                    else:
                        llm_cache.append(llm_factory())
                runner_args = {
                    "llm": llm_cache[0], "history": history, "description": description,
                    "progress": lambda event: emit({"type": "progress", **event}),
                }
                if log_text:
                    runner_args["log_text"] = log_text
                    runner_args["log_domain"] = log_domain
                if resume:
                    runner_args["resume"] = True
                else:
                    InvestigationStore(Path(session.name)).purge("MANUAL001")    # a new case replaces the old one
                result = runner(comment, Path(session.name), **runner_args)
                emit({"type": "result", "result": result})
            except DemoDisconnected:
                pass
            except ValueError as error:
                # Input and state problems (for example nothing to continue) carry a safe, written message.
                if not disconnected.is_set():
                    try:
                        emit({"type": "error", "message": str(error) or "Run failed."})
                    except DemoDisconnected:
                        pass
            except Exception:
                if not disconnected.is_set():
                    try:
                        emit({"type": "error", "message": "Run failed. Check VPN, model access and service availability."})
                    except DemoDisconnected:
                        pass
            finally:
                gate.release()
                if not disconnected.is_set():
                    try:
                        messages.put_nowait({"type": "end"})
                    except queue.Full:
                        pass

        def generate():
            try:
                while True:
                    try:
                        event = messages.get(timeout=10)
                    except queue.Empty:
                        yield json.dumps({"type": "heartbeat"}) + "\n"
                        continue
                    yield json.dumps(event, ensure_ascii=False) + "\n"
                    if event["type"] == "end":
                        break
            finally:
                disconnected.set()

        threading.Thread(target=worker, daemon=True, name="investigation-web-run").start()
        return Response(stream_with_context(generate()), mimetype="application/x-ndjson",
                        headers={"X-Accel-Buffering": "no"})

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
        state = InvestigationStore(inv_root).load(case_nbr)
        if state is None:
            return jsonify(error=f"No saved investigation state for case {case_nbr}. Run it from Handsfree "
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