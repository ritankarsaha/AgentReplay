"""Bounded, single-line exception text for anything that gets *stored* or shown.

Exception messages from LLM/DB clients can echo request content, so they must
never reach logs or metrics (those use only the exception class name). The one
place a message is kept is `runs.diagnosis["error"]`, which the owning project
sees in the viewer; there it is reduced to a single short line.
"""
from __future__ import annotations

import re

DEFAULT_LIMIT = 200

# Any run of whitespace/control characters (newlines, tabs, NULs, ...) -> one space.
_COLLAPSE = re.compile(r"[\s\x00-\x1f\x7f]+")


def safe_error(exc: BaseException, limit: int = DEFAULT_LIMIT) -> str:
    """`"ClassName: message"`, whitespace-collapsed and at most `limit` chars.

    The class name is always preserved in full; only the message is truncated
    (with a trailing ellipsis that counts toward `limit`).
    """
    name = type(exc).__name__
    message = _COLLAPSE.sub(" ", str(exc)).strip()
    if not message:
        return name
    text = f"{name}: {message}"
    if len(text) <= limit:
        return text
    return text[: max(len(name) + 1, limit - 1)].rstrip() + "…"
