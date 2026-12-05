"""Per-call LLM cost estimation.

Computed from the token `usage` already present in every recorded `llm` span's
output -- nothing extra is stored in the span payload, so replay fixtures and
fingerprints are untouched. Estimates for budgeting the hackathon credit pool,
not a billing source of truth. Unknown models cost `None` (never guessed).
"""

from __future__ import annotations

import json
import math
from typing import Any, Mapping, Optional

# (input, output) USD per 1M tokens. Matched by longest model-name prefix.
PRICES_PER_M_USD: dict[str, tuple[float, float]] = {
    "muse-spark": (1.25, 4.25),
}

PRICE_PER_M_INPUT_USD, PRICE_PER_M_OUTPUT_USD = PRICES_PER_M_USD["muse-spark"]


def parse_extra_prices(raw_json: Optional[str]) -> dict[str, tuple[float, float]]:
    if not raw_json:
        return {}
    try:
        parsed = json.loads(raw_json)
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, tuple[float, float]] = {}
    for prefix, pair in parsed.items():
        if not isinstance(prefix, str) or not prefix.strip():
            continue
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        inp, outp = pair[0], pair[1]
        if isinstance(inp, bool) or isinstance(outp, bool):
            continue
        if not isinstance(inp, (int, float)) or not isinstance(outp, (int, float)):
            continue
        inp_f, outp_f = float(inp), float(outp)
        if not (math.isfinite(inp_f) and math.isfinite(outp_f)) or inp_f < 0 or outp_f < 0:
            continue
        out[prefix.strip()] = (inp_f, outp_f)
    return out


def price_for(
    model: Optional[str],
    *,
    extra_prices: Optional[Mapping[str, tuple[float, float]]] = None,
) -> Optional[tuple[float, float]]:
    if not model:
        return None
    table: dict[str, tuple[float, float]] = dict(PRICES_PER_M_USD)
    if extra_prices:
        table.update(extra_prices)
    best = max(
        (prefix for prefix in table if model.startswith(prefix)),
        key=len,
        default=None,
    )
    return table[best] if best else None


def is_model_priced(
    model: Optional[str],
    *,
    extra_prices: Optional[Mapping[str, tuple[float, float]]] = None,
) -> bool:
    return price_for(model, extra_prices=extra_prices) is not None


def estimate_cost_usd(
    prompt_tokens: int,
    completion_tokens: int,
    model: str = "muse-spark",
    *,
    extra_prices: Optional[Mapping[str, tuple[float, float]]] = None,
) -> Optional[float]:
    prices = price_for(model, extra_prices=extra_prices)
    if prices is None:
        return None
    return round(
        prompt_tokens * prices[0] / 1_000_000 + completion_tokens * prices[1] / 1_000_000, 6
    )


def tokens_from_usage(usage: Any) -> tuple[int, int]:
    if not isinstance(usage, dict):
        return 0, 0
    prompt = usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0
    completion = usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0
    return int(prompt), int(completion)


def usage_cost_usd(
    usage: Any,
    model: Optional[str] = None,
    *,
    extra_prices: Optional[Mapping[str, tuple[float, float]]] = None,
) -> Optional[float]:
    if not isinstance(usage, dict):
        return None
    prompt, completion = tokens_from_usage(usage)
    if prompt or completion:
        computed = estimate_cost_usd(prompt, completion, model or "", extra_prices=extra_prices)
        if computed is not None:
            return computed
    explicit = usage.get("cost_usd")
    if (
        isinstance(explicit, (int, float))
        and not isinstance(explicit, bool)
        and math.isfinite(float(explicit))
        and float(explicit) >= 0
    ):
        return round(float(explicit), 6)
    return None


def estimate_reservation_usd(
    prompt_chars: int,
    max_output_tokens: int,
    model: Optional[str],
    *,
    extra_prices: Optional[Mapping[str, tuple[float, float]]] = None,
) -> Optional[float]:
    if price_for(model, extra_prices=extra_prices) is None:
        return None
    prompt_tokens = max(1, (max(0, prompt_chars) + 3) // 4)
    return estimate_cost_usd(
        prompt_tokens, max(0, max_output_tokens), model or "", extra_prices=extra_prices
    )


def extract_provider_usage(usage: Any, model: str) -> Optional[dict[str, Any]]:
    if usage is None:
        return None
    if isinstance(usage, dict):
        prompt = usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0
        completion = usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0
    else:
        prompt = getattr(usage, "prompt_tokens", None)
        if prompt is None:
            prompt = getattr(usage, "input_tokens", 0)
        completion = getattr(usage, "completion_tokens", None)
        if completion is None:
            completion = getattr(usage, "output_tokens", 0)
        prompt = prompt or 0
        completion = completion or 0
    prompt_i = int(prompt)
    completion_i = int(completion)
    if not (prompt_i or completion_i):
        return None
    out: dict[str, Any] = {"prompt_tokens": prompt_i, "completion_tokens": completion_i}
    cost = estimate_cost_usd(prompt_i, completion_i, model)
    if cost is not None:
        out["cost_usd"] = cost
    return out


def reservation_amount_usd(
    prompt_chars: int,
    model: Optional[str],
    *,
    reserve_output_tokens: int,
    fallback_reserve_usd: Optional[float] = None,
    extra_prices: Optional[Mapping[str, tuple[float, float]]] = None,
) -> float:
    estimated = estimate_reservation_usd(
        prompt_chars,
        reserve_output_tokens,
        model,
        extra_prices=extra_prices,
    )
    if estimated is not None:
        return estimated
    if fallback_reserve_usd is not None and fallback_reserve_usd > 0:
        return float(fallback_reserve_usd)
    return 0.0


class ProviderResponseError(RuntimeError):
    def __init__(self, message: str, *, usage: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.usage = usage


def span_cost_usd(span_input: Any, span_output: Any) -> Optional[float]:
    if not isinstance(span_output, dict):
        return None
    model = span_output.get("model") or (
        span_input.get("model") if isinstance(span_input, dict) else None
    )
    prompt, completion = tokens_from_usage(span_output.get("usage"))
    if not (prompt or completion):
        return None
    return estimate_cost_usd(prompt, completion, model or "")
