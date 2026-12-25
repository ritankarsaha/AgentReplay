from __future__ import annotations

from enum import Enum
from typing import Optional, Set

import httpx

from ..exceptions import ConfigurationError, ReplayDivergence


class Outcome(str, Enum):
    PASS = "pass"
    REGRESSION = "regression"
    DIVERGENCE = "divergence"
    ERROR = "error"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"


_INFRA_CLASS_NAMES = frozenset(
    {
        "SemanticJudgeNotConfigured",
        "TraceFetchError",
        "AuthenticationError",
        "PermissionDeniedError",
        "APIConnectionError",
        "APITimeoutError",
        "InternalServerError",
        "RateLimitError",
        "ServiceUnavailableError",
    }
)

_CREDENTIAL_MSG_MARKERS = (
    "could not resolve authentication method",
    "missing credentials",
    "api_key client option must be set",
    "no api key",
    "anthropic_api_key",
    "openai_api_key",
    "agentreplay_api_key",
)


def _iter_exception_chain(exc: BaseException):
    seen: Set[int] = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        yield cur
        cur = cur.__cause__ or cur.__context__


def _is_single_infra_error(exc: BaseException) -> bool:
    if isinstance(
        exc,
        (
            ConfigurationError,
            ImportError,
            ConnectionError,
            TimeoutError,
            httpx.HTTPError,
        ),
    ):
        return True

    cls = type(exc)
    if cls.__name__ in _INFRA_CLASS_NAMES:
        return True

    # Entrypoint resolution failures subclass ValueError (EntrypointResolutionError).
    if cls.__name__ == "EntrypointResolutionError":
        return True

    # Provider SDKs raise generic errors (e.g. OpenAIError, Anthropic TypeError)
    # when env credentials are absent.
    if cls.__module__.startswith(("openai", "anthropic", "litellm")) or isinstance(exc, TypeError):
        msg = str(exc).lower()
        if any(marker in msg for marker in _CREDENTIAL_MSG_MARKERS):
            return True

    return False


def is_infrastructure_error(exc: BaseException) -> bool:
    """Return True if `exc` (or its cause chain) reflects setup/import/credential/network failure."""
    return any(_is_single_infra_error(node) for node in _iter_exception_chain(exc))


def classify_exception(exc: BaseException) -> Outcome:
    """Classify an exception from a regression trial or generated test."""
    for node in _iter_exception_chain(exc):
        if isinstance(node, ReplayDivergence):
            return Outcome.DIVERGENCE
    if is_infrastructure_error(exc):
        return Outcome.ERROR
    return Outcome.REGRESSION
