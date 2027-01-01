"""`agentreplay doctor` -- verify an install end to end in one command.

Checks the three things that break first-run setups: no/placeholder API key,
an unreachable or wrong endpoint, and a rejected key. Then sends one real
test span so the user sees a run appear in the dashboard (the north-star
"pip install -> first trace" moment).
"""
from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List, Optional

import httpx

from .config import DEFAULT_ENDPOINT
from .fingerprint import compute_fingerprint


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


def run_doctor(
    *,
    endpoint: Optional[str] = None,
    api_key: Optional[str] = None,
    timeout: float = 10.0,
    client: Optional[httpx.Client] = None,
) -> List[Check]:
    endpoint = (endpoint or os.environ.get("AGENTREPLAY_ENDPOINT") or DEFAULT_ENDPOINT).rstrip("/")
    api_key = api_key or os.environ.get("AGENTREPLAY_API_KEY")
    checks: List[Check] = []

    if not api_key:
        checks.append(Check("API key", False, "AGENTREPLAY_API_KEY is not set (create one in the dashboard)"))
        return checks
    shown = f"{api_key[:7]}..." if len(api_key) > 10 else "(short)"
    checks.append(Check("API key", True, f"found {shown}"))

    http = client or httpx.Client(timeout=timeout)
    try:
        try:
            health = http.get(f"{endpoint}/healthz")
        except httpx.HTTPError as exc:
            checks.append(Check("Endpoint reachable", False, f"{endpoint}: {exc}"))
            return checks
        if health.status_code != 200:
            checks.append(Check("Endpoint reachable", False, f"{endpoint}/healthz -> {health.status_code}"))
            return checks
        checks.append(Check("Endpoint reachable", True, endpoint))

        headers = {"Authorization": f"Bearer {api_key}"}
        try:
            auth = http.get(f"{endpoint}/v1/runs", params={"limit": 1}, headers=headers)
        except httpx.HTTPError as exc:
            checks.append(Check("API key accepted", False, f"/v1/runs: {exc}"))
            return checks
        if auth.status_code == 401:
            checks.append(Check("API key accepted", False, "the server rejected this key (rotated or mistyped?)"))
            return checks
        if auth.status_code != 200:
            checks.append(Check("API key accepted", False, f"/v1/runs -> {auth.status_code}: {auth.text[:120]}"))
            return checks
        checks.append(Check("API key accepted", True, "authenticated"))

        run_id = f"doctor-{uuid.uuid4()}"
        now = datetime.now(timezone.utc).isoformat()
        span = {
            "id": str(uuid.uuid4()),
            "run_id": run_id,
            "parent_id": None,
            "type": "checkpoint",
            "name": "agentreplay.doctor",
            "input": {"note": "connectivity check from `agentreplay doctor`"},
            "output": {"ok": True},
            "error": None,
            "started_at": now,
            "duration_ms": 0.0,
            "fingerprint": compute_fingerprint({"doctor": run_id}),
        }
        try:
            sent = http.post(f"{endpoint}/v1/spans", json={"spans": [span]}, headers=headers)
        except httpx.HTTPError as exc:
            checks.append(Check("Test span ingested", False, f"/v1/spans: {exc}"))
            return checks
        if sent.status_code != 202:
            checks.append(Check("Test span ingested", False, f"/v1/spans -> {sent.status_code}: {sent.text[:120]}"))
            return checks
        checks.append(Check("Test span ingested", True, f"run {run_id} should now be in your dashboard"))
    finally:
        if client is None:
            http.close()
    return checks


# (label, distribution name, what `agentreplay.init()` records for it)
_FRAMEWORKS = (
    ("Anthropic SDK", "anthropic", "LLM calls (messages.create, sync + async)"),
    ("OpenAI SDK", "openai", "LLM calls (chat.completions, responses); also NVIDIA NIM and other OpenAI-compatible servers"),
    ("Google GenAI SDK", "google-genai", "generate_content and generate_content_stream (sync + async; 1.x)"),
    ("Mistral SDK", "mistralai", "chat complete/stream (sync + async; 2.x, Python 3.10+)"),
    ("AWS Bedrock (boto3)", "boto3", "Bedrock Runtime Converse, ConverseStream and InvokeModelWithResponseStream"),
    ("AWS Bedrock (aiobotocore)", "aiobotocore", "async Bedrock Runtime Converse, ConverseStream and InvokeModelWithResponseStream"),
    ("LiteLLM", "litellm", "LLM calls (completion/acompletion) -- also what CrewAI uses for non-OpenAI/Anthropic models"),
    ("LangChain", "langchain-core", "every BaseTool run as a tool span (add the LangGraph callback handler for node spans)"),
    ("LangGraph", "langgraph", "node/state spans via AgentReplayCallbackHandler (see QUICKSTART)"),
    ("CrewAI", "crewai", "every tool an agent runs; LLM calls via the provider SDK / LiteLLM"),
    ("OpenAI Agents SDK", "openai-agents", "LLM calls; wrap tools with @agentreplay.tool UNDER @function_tool"),
)


def detect_frameworks() -> List[Check]:
    """Which supported agent libraries are installed here, and what gets recorded for each."""
    from importlib import metadata

    found: List[Check] = []
    for label, dist, covers in _FRAMEWORKS:
        try:
            version = metadata.version(dist)
        except metadata.PackageNotFoundError:
            continue
        major = {"google-genai": {"1"}, "mistralai": {"2"}, "boto3": {"1"}, "aiobotocore": {"2", "3"}}.get(dist)
        if major is not None and version.split(".", 1)[0] not in major:
            found.append(Check(label, False, f"{version} -- unsupported provider SDK version; use the documented extra"))
        else:
            found.append(Check(label, True, f"{version} -- {covers}"))
    if not found:
        found.append(
            Check("Agent libraries", False, "none of the supported provider or framework libraries found in this environment")
        )
    return found


def check_entrypoint(spec: str) -> Check:
    """Can `agentreplay replay` / a generated test import and call this entrypoint?"""
    from .replay.runner import resolve_entrypoint

    try:
        func = resolve_entrypoint(spec)
    except ValueError as exc:
        return Check("Entrypoint", False, str(exc))
    except Exception as exc:  # importing user code can raise anything
        return Check("Entrypoint", False, f"importing '{spec}' raised {type(exc).__name__}: {exc}")
    import inspect

    try:
        params = [
            p for p in inspect.signature(func).parameters.values()
            if p.default is inspect.Parameter.empty and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
        ]
    except (TypeError, ValueError):
        params = []
    if len(params) > 1:
        names = ", ".join(p.name for p in params)
        return Check("Entrypoint", False, f"requires {len(params)} arguments ({names}); it may take at most one (the recorded input)")
    shape = "takes the recorded input" if params else "takes no arguments"
    return Check("Entrypoint", True, f"{spec} is importable and callable ({shape})")
