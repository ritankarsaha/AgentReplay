"""Run one tiny live provider call, then prove strict replay is offline.

The exporter is redirected to an in-memory HTTP transport: this test exercises
provider APIs, not the AgentReplay hosted ingest service.
"""

from __future__ import annotations

import os
import sys
from typing import Callable

import httpx

import agentreplay
from agentreplay import exporter
from agentreplay.collector import get_collector
from agentreplay.replay import replay_mode


def _skip(reason: str) -> None:
    message = f"SKIPPED: {reason}"
    print(message)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"\n### Live provider contract\n\n{message}\n")
    raise SystemExit(0)


def _mock_ingest_client(config: object) -> httpx.Client:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(202, request=request)

    return httpx.Client(
        base_url=getattr(config, "endpoint"),
        transport=httpx.MockTransport(respond),
    )


def _provider_call(provider: str) -> Callable[[], object]:
    if provider == "anthropic":
        import anthropic

        client = anthropic.Anthropic(
            api_key=os.environ["ANTHROPIC_API_KEY"],
            max_retries=0,
            timeout=30.0,
        )
        model = os.getenv("ANTHROPIC_MODEL") or "claude-haiku-4-5"

        def call() -> object:
            return client.messages.create(
                model=model,
                max_tokens=16,
                messages=[{"role": "user", "content": "Reply with the single word: ok"}],
            )

        return call

    if provider == "openai":
        from openai import OpenAI

        client = OpenAI(
            api_key=os.environ["OPENAI_API_KEY"],
            max_retries=0,
            timeout=30.0,
        )
        model = os.getenv("OPENAI_MODEL") or "gpt-4o-mini"

        def call() -> object:
            return client.chat.completions.create(
                model=model,
                max_tokens=16,
                messages=[{"role": "user", "content": "Reply with the single word: ok"}],
            )

        return call

    if provider == "nim":
        from openai import OpenAI

        client = OpenAI(
            api_key=os.environ["NVIDIA_API_KEY"],
            base_url=os.getenv("NIM_BASE_URL") or "https://integrate.api.nvidia.com/v1",
            max_retries=0,
            timeout=30.0,
        )
        model = os.getenv("NIM_MODEL") or "meta/llama-3.1-8b-instruct"

        def call() -> object:
            return client.chat.completions.create(
                model=model,
                max_tokens=16,
                messages=[{"role": "user", "content": "Reply with the single word: ok"}],
            )

        return call

    if provider == "litellm":
        import litellm

        model = os.getenv("LITELLM_MODEL") or "openai/gpt-4o-mini"
        api_key = os.environ["LITELLM_API_KEY"]
        api_base = os.getenv("LITELLM_API_BASE") or None

        def call() -> object:
            kwargs = {
                "model": model,
                "api_key": api_key,
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "Reply with the single word: ok"}],
                "num_retries": 0,
                "timeout": 30,
            }
            if api_base:
                kwargs["api_base"] = api_base
            return litellm.completion(**kwargs)

        return call

    raise ValueError(f"Unsupported CONTRACT_PROVIDER: {provider!r}")


def main() -> int:
    provider = os.getenv("CONTRACT_PROVIDER", "").strip().lower()
    required_keys = {
        "anthropic": "ANTHROPIC_API_KEY",
        "openai": "OPENAI_API_KEY",
        "nim": "NVIDIA_API_KEY",
        "litellm": "LITELLM_API_KEY",
    }
    if provider not in required_keys:
        raise ValueError(f"Unknown CONTRACT_PROVIDER: {provider!r}")

    key_name = required_keys[provider]
    if not os.getenv(key_name):
        _skip(f"{key_name} is not configured in repository Actions secrets.")

    # Keep the AgentReplay exporter local; only the provider request below uses
    # the network. A tiny token cap and one request bound the API spend.
    exporter._build_client = _mock_ingest_client
    get_collector().clear()
    agentreplay.init(
        api_key="nightly-contract-local-only",
        endpoint="http://agentreplay.invalid",
        flush_interval=3600,
        max_batch_size=10,
    )

    spans = []
    try:
        call = _provider_call(provider)
        live_response = call()
        spans = [span.to_dict() for span in agentreplay.get_recorded_spans()]
        if len(spans) != 1:
            raise AssertionError(
                f"Expected exactly one recorded LLM span for {provider}; got {len(spans)}."
            )
        if spans[0]["error"] is not None or spans[0]["output"] is None:
            raise AssertionError(f"The {provider} call did not produce a successful recorded span.")

        agentreplay.shutdown()

        with replay_mode(spans, strict_matching=True) as session:
            replayed_response = call()
            if replayed_response is None:
                raise AssertionError(f"Strict replay returned no response for {provider}.")
            if session.remaining_count() != 0:
                raise AssertionError(
                    f"Strict replay left {session.remaining_count()} recorded call(s) unused."
                )

        print(
            f"PASS: {provider} recorded one real API response and served it from strict replay."
        )
        return 0
    finally:
        agentreplay.shutdown()


if __name__ == "__main__":
    sys.exit(main())
