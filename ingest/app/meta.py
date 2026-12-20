"""Meta Model API (Muse Spark) backend, OpenAI-compatible, with two quirks:

- `tool_choice` only accepts "auto" (forced/named is a 400), so we rely on the
  prompt and fall back to a JSON object in the message text.
- Reasoning tokens count against `max_tokens`; a low cap returns empty content.
"""

from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass
from typing import Any, Optional

from .pricing import estimate_cost_usd

try:
    import openai  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    openai = None  # type: ignore[assignment]

DEFAULT_MAX_TOKENS = 4096
REQUEST_TIMEOUT_S = 60.0
MAX_RETRIES = 2
BASE_BACKOFF_S = 1.0
MAX_BACKOFF_S = 8.0


class MetaResponseError(Exception):
    """No usable structured output from the model."""


@dataclass
class MetaToolResult:
    arguments: dict
    prompt_tokens: int
    completion_tokens: int
    reasoning_tokens: int
    cost_usd: float

    def usage_dict(self) -> dict:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "cost_usd": self.cost_usd,
        }


_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)


def _parse_json_object(text: Optional[str]) -> Optional[dict]:
    if not text:
        return None
    match = _JSON_OBJECT.search(text)
    if not match:
        return None
    try:
        parsed = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _is_retryable_error(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if status in (408, 429, 500, 502, 503, 504):
        return True
    name = type(exc).__name__.lower()
    return "timeout" in name or "connection" in name or "ratelimit" in name


def call_meta_tool(
    *,
    api_key: str,
    base_url: str,
    model: str,
    system: str,
    user: str,
    tool_name: str,
    tool_description: str,
    parameters: dict,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    timeout_s: float = REQUEST_TIMEOUT_S,
) -> MetaToolResult:
    if openai is None:
        raise RuntimeError("openai package is not installed")

    client = openai.OpenAI(api_key=api_key, base_url=base_url, timeout=timeout_s)
    response: Any = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            response = client.chat.completions.create(
                model=model,
                max_tokens=max_tokens,
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": tool_name,
                            "description": tool_description,
                            "parameters": parameters,
                        },
                    }
                ],
                tool_choice="auto",
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            )
            break
        except Exception as exc:
            if attempt >= MAX_RETRIES or not _is_retryable_error(exc):
                raise
            delay = min(MAX_BACKOFF_S, BASE_BACKOFF_S * (2**attempt))
            jitter = random.uniform(0, delay * 0.25)
            time.sleep(delay + jitter)

    if response is None or not response.choices:
        raise MetaResponseError("Empty choices returned by Meta backend")

    message = response.choices[0].message
    usage = getattr(response, "usage", None)
    prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
    details = getattr(usage, "completion_tokens_details", None)
    reasoning_tokens = int(getattr(details, "reasoning_tokens", 0) or 0)
    cost_usd = estimate_cost_usd(model, prompt_tokens, completion_tokens)

    tool_calls = getattr(message, "tool_calls", None) or []
    for call in tool_calls:
        fn = getattr(call, "function", None)
        if fn and getattr(fn, "name", None) == tool_name:
            raw_args = getattr(fn, "arguments", "") or ""
            try:
                parsed_args = json.loads(raw_args)
            except json.JSONDecodeError as exc:
                raise MetaResponseError(f"Invalid tool JSON arguments: {exc}") from exc
            if isinstance(parsed_args, dict):
                return MetaToolResult(
                    arguments=parsed_args,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    reasoning_tokens=reasoning_tokens,
                    cost_usd=cost_usd,
                )

    content = getattr(message, "content", None)
    if isinstance(content, list):
        content = "\n".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in content
        )
    parsed_fallback = _parse_json_object(content)
    if parsed_fallback is not None:
        return MetaToolResult(
            arguments=parsed_fallback,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            reasoning_tokens=reasoning_tokens,
            cost_usd=cost_usd,
        )

    raise MetaResponseError("Meta backend returned no structured tool call or JSON object")
