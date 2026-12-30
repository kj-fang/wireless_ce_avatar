"""Capability-driven Flask Blueprint factory for chatbot profiles."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Collection, Mapping

from flask import Blueprint, jsonify, session
from flask.sessions import NullSession

from services.chatbot.session import (
    ChatbotUseCases,
    UseCaseResult,
    choose_skills_yaml,
)


ViewHandler = Callable[..., Any]


@dataclass(frozen=True)
class RouteSpec:
    rule: str
    endpoint: str
    methods: tuple[str, ...]
    capability: str | None = None


# One canonical public HTTP contract. A profile enables optional groups through
# data in configs/chatbot_ui.py; route modules no longer repeat decorators.
ROUTE_SPECS: tuple[RouteSpec, ...] = (
    RouteSpec("/", "index", ("GET",)),
    RouteSpec("/browse", "browse", ("GET",)),
    RouteSpec("/set_log", "set_log", ("POST",)),
    RouteSpec("/preview_log", "preview_log", ("GET",), "log_preview"),
    RouteSpec("/preview_log_chunk", "preview_log_chunk", ("GET",), "log_preview"),
    RouteSpec("/default_tat_filter", "default_tat_filter", ("GET",), "log_preview"),
    RouteSpec("/browse_tat_filter", "browse_tat_filter", ("POST",), "log_preview"),
    RouteSpec("/remember_tat_filter", "remember_tat_filter", ("POST",), "log_preview"),
    RouteSpec("/explain_snippet", "explain_snippet", ("POST",), "log_preview"),
    RouteSpec("/echo_chat", "echo_chat", ("POST",), "echo_chat"),
    RouteSpec("/chat", "chat", ("POST",)),
    RouteSpec("/chat/stop", "chat_stop", ("POST",)),
    RouteSpec("/reset", "reset", ("POST",)),
    # Hands a decoded Wi-Fi/BT log over from download_result. NW reads a
    # Sleep Study report instead, so it switches this group off.
    RouteSpec("/prepare", "prepare", ("POST",), "prepare"),
    RouteSpec("/browse_yaml", "browse_yaml", ("GET",)),
    RouteSpec("/load_skills_yaml", "load_skills_yaml_route", ("POST",)),
    RouteSpec("/reload_from_shared", "reload_from_shared", ("POST",)),
    RouteSpec("/skills", "get_skills", ("GET",)),
    RouteSpec("/get_issue_context", "get_issue_context", ("GET",)),
    # /find_best_log is deliberately NOT here. Picking one capture out of a
    # list of ETL paths never touches an agent, a conversation or a skill, so
    # it is not part of a chatbot profile's contract — it is served once by
    # blueprints/log_parser as POST /log_parser/find_best_log.
    RouteSpec(
        "/suggest_issue_times",
        "suggest_issue_times",
        ("POST",),
        "issue_time",
    ),
    RouteSpec("/history/list", "history_list", ("GET",), "history"),
    RouteSpec("/history/stream", "history_stream", ("GET",), "history"),
    RouteSpec("/history/get", "history_get", ("GET",), "history"),
    RouteSpec("/history/delete", "history_delete", ("POST",), "history"),
    RouteSpec("/history/rename", "history_rename", ("POST",), "history"),
    RouteSpec("/history/pin", "history_pin", ("POST",), "history"),
    RouteSpec("/history/load", "history_load", ("POST",), "history"),
    # Session teardown, not a history feature: every profile needs it so a
    # page reloaded after "Back to Avatar" starts clean.
    #
    # POST, not GET. It discards the session agent -- the loaded log, the
    # conversation, the primed context -- and a GET that destroys state is
    # reachable by anything that follows a link without being asked to: a
    # browser prefetching the top bar's href on hover, a link scanner, a
    # stray click on a control sitting at the window edge. The symptom is
    # baffling from the page's side, because the sidebar still shows the log
    # path it put there itself while the server has already forgotten it, and
    # the next question comes back "No log file loaded."
    RouteSpec("/back_to_avatar", "back_to_avatar", ("POST",)),
    RouteSpec(
        "/append_skills_yaml",
        "append_skills_yaml_route",
        ("POST",),
        "skill_append",
    ),
    RouteSpec(
        "/skills_yaml_status",
        "skills_yaml_status",
        ("GET",),
        "skill_editor",
    ),
    RouteSpec(
        "/skills_yaml_use_cloud",
        "skills_yaml_use_cloud",
        ("POST",),
        "skill_editor",
    ),
    RouteSpec(
        "/skills_yaml_use_user",
        "skills_yaml_use_user",
        ("POST",),
        "skill_editor",
    ),
    RouteSpec(
        "/refresh_cloud_baseline",
        "refresh_cloud_baseline_route",
        ("POST",),
        "skill_editor",
    ),
    RouteSpec(
        "/load_local_skills_yaml",
        "load_local_skills_yaml",
        ("GET",),
        "skill_editor",
    ),
    RouteSpec(
        "/save_local_skills_yaml",
        "save_local_skills_yaml",
        ("POST",),
        "skill_editor",
    ),
    RouteSpec(
        "/delete_local_skill",
        "delete_local_skill",
        ("POST",),
        "skill_editor",
    ),
    RouteSpec(
        "/upload_modified_yaml",
        "upload_modified_yaml",
        ("POST",),
        "skill_editor",
    ),
    # The prompt editor: the same lifecycle as the skills YAML, for the text
    # that makes an agent a domain expert. One group, so a profile opts in by
    # listing "prompt_editor" in its UI features.
    RouteSpec("/prompts/status", "prompts_status", ("GET",), "prompt_editor"),
    RouteSpec("/prompts/get", "prompts_get", ("GET",), "prompt_editor"),
    RouteSpec("/prompts/save", "prompts_save", ("POST",), "prompt_editor"),
    RouteSpec("/prompts/keep", "prompts_keep", ("POST",), "prompt_editor"),
    RouteSpec("/prompts/use_source", "prompts_use_source", ("POST",), "prompt_editor"),
    RouteSpec("/prompts/revert", "prompts_revert", ("POST",), "prompt_editor"),
    RouteSpec(
        "/prompts/refresh_shared",
        "prompts_refresh_shared",
        ("POST",),
        "prompt_editor",
    ),
    RouteSpec("/prompts/upload", "prompts_upload", ("POST",), "prompt_editor"),
    RouteSpec(
        "/analyze_sleepstudy",
        "analyze_sleepstudy",
        ("POST",),
        "sleepstudy",
    ),
    RouteSpec(
        "/sleepstudy_plan",
        "sleepstudy_plan",
        ("POST",),
        "sleepstudy",
    ),
    RouteSpec(
        "/sleepstudy_driver_check",
        "sleepstudy_driver_check",
        ("POST",),
        "sleepstudy",
    ),
    RouteSpec(
        "/sleepstudy_run_start",
        "sleepstudy_run_start",
        ("POST",),
        "sleepstudy",
    ),
    RouteSpec(
        "/sleepstudy_summary",
        "sleepstudy_summary",
        ("POST",),
        "sleepstudy",
    ),
    RouteSpec(
        "/analyze_sleepstudy_point",
        "analyze_sleepstudy_point",
        ("POST",),
        "sleepstudy",
    ),
)


@dataclass(frozen=True)
class ChatbotBlueprintConfig:
    name: str
    import_name: str
    url_prefix: str
    capabilities: Collection[str]
    get_agent: Callable[[], Any]
    handlers: Mapping[str, ViewHandler]
    #: Optional side effect to run before the shared /reset use case.
    on_reset: Callable[[], Any] | None = None


# Lets a profile opt into a route group by listing a capability string,
# instead of every route file conditionally wrapping (or omitting) its own
# @app.route decorator per profile — adding "history" here is a one-line
# change instead of touching bt/log/nw's route files individually.
def enabled_route_specs(capabilities: Collection[str]) -> tuple[RouteSpec, ...]:
    enabled = set(capabilities)
    return tuple(
        spec
        for spec in ROUTE_SPECS
        if spec.capability is None or spec.capability in enabled
    )


def route_contract(
    capabilities: Collection[str],
) -> dict[str, set[str]]:
    """Expose the generated route contract for tests and diagnostics."""
    return {
        spec.rule: set(spec.methods)
        for spec in enabled_route_specs(capabilities)
    }


def handler_map(
    namespace: Mapping[str, Any],
    capabilities: Collection[str],
) -> dict[str, ViewHandler]:
    """Build and validate an adapter map from a domain module namespace."""
    shared_endpoints = {
        "reset",
        "get_skills",
        "browse_yaml",
    }
    required = {
        spec.endpoint
        for spec in enabled_route_specs(capabilities)
        if spec.endpoint not in shared_endpoints
    }
    # Fails at import time if a profile forgot a handler its own enabled
    # capabilities require. The alternative is a 404 a user hits at runtime —
    # possibly weeks after the change that caused it — instead of the app
    # refusing to boot the moment the mistake is made.
    missing = sorted(name for name in required if not callable(namespace.get(name)))
    if missing:
        raise RuntimeError(
            "Chatbot adapter is missing route handlers: " + ", ".join(missing)
        )
    return {name: namespace[name] for name in required}


def _json_result(result: UseCaseResult):
    response = jsonify(result.payload)
    response.status_code = result.status
    return response


def create_chatbot_blueprint(config: ChatbotBlueprintConfig) -> Blueprint:
    """Create one Blueprint from a route contract and a thin domain adapter."""
    blueprint = Blueprint(
        config.name,
        config.import_name,
        url_prefix=config.url_prefix,
    )
    use_cases = ChatbotUseCases(config.get_agent)

    def reset():
        # A reset starts a genuinely new conversation. Profiles that key
        # analytics off a conversation id (NW's Gather records) rotate theirs
        # here so turns stop accumulating into the previous one.
        if config.on_reset is not None:
            config.on_reset()
        result = use_cases.reset_conversation()
        if result.payload.get("success") and not isinstance(session._get_current_object(), NullSession):
            # A new draft must not re-adopt the previous conversation's
            # detached job agent (and its custom prompt/skills) on Send.
            session.pop("feedback_conversation_id", None)
        return _json_result(result)

    def get_skills():
        return _json_result(use_cases.get_skills())

    def browse_yaml():
        return jsonify({
            "success": True,
            "path": choose_skills_yaml(),
        })

    # The only 3 endpoints whose *definition* — not just registration — lives
    # in one place for all profiles. Everything else is either profile-local
    # (e.g. chat) or imported from shared_routes.py's build_shared_handlers().
    shared_handlers: dict[str, ViewHandler] = {
        "reset": reset,
        "get_skills": get_skills,
        "browse_yaml": browse_yaml,
    }

    # One registration loop stands in for what used to be a hand-written
    # @bp.route(...) decorator per endpoint, repeated near-identically across
    # all 3 profile route files — this is the only add_url_rule call site now.
    for spec in enabled_route_specs(config.capabilities):
        view = shared_handlers.get(spec.endpoint) or config.handlers.get(spec.endpoint)
        if view is None:
            raise RuntimeError(
                f"Profile '{config.name}' has no handler for '{spec.endpoint}'."
            )
        blueprint.add_url_rule(
            spec.rule,
            endpoint=spec.endpoint,
            view_func=view,
            methods=list(spec.methods),
        )

    return blueprint
