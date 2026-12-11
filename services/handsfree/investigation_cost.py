"""The money side of a run's model usage, for display: each call's cost and the total, from the stored token
counts and the shared price table (configs/llm_pricing). A model with no known rate is reported as unpriced;
no rate is ever guessed."""
from __future__ import annotations

from typing import Any

from configs.llm_pricing import PRICING_VERSION, cost_for


def usage_cost(usage_calls: Any) -> dict:
    """{"by_call": {call_id: usd or None}, "total_usd": float, "unpriced_models": [...], "pricing_version": str}.
    `total_usd` adds only the calls that could be priced; `unpriced_models` names the rest."""
    by_call: dict[str, float | None] = {}
    total = 0.0
    unpriced: list[str] = []
    for call in usage_calls or []:
        if not isinstance(call, dict):
            continue
        model = str(call.get("model_or_deployment") or "")
        settled = cost_for(model, {
            "input_tokens": call.get("input_tokens"), "output_tokens": call.get("output_tokens"),
            "cache_read_tokens": call.get("cache_read_tokens"), "cache_write_tokens": call.get("cache_write_tokens")})
        by_call[str(call.get("call_id") or "")] = settled["total"] if settled else None
        if settled:
            total += settled["total"]
        elif model and model not in unpriced:
            unpriced.append(model)
    return {"by_call": by_call, "total_usd": round(total, 6), "unpriced_models": unpriced,
            "pricing_version": PRICING_VERSION}
