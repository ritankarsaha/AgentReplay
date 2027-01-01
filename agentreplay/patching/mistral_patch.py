from __future__ import annotations

from .providers import ProviderPatcher, ProviderTarget

# mistralai v1 exposes `client.chat` as a `Chat` resource with sync + async,
# regular + streaming methods. Older clients exposed the same entry points on
# `Mistral` itself; both are resolved via candidate paths/classes.
TARGETS = (
    ProviderTarget(
        call_site="mistralai.chat.complete",
        module_paths=("mistralai.chat", "mistralai.client", "mistralai"),
        class_names=("Chat", "Mistral"),
        method_name="complete",
    ),
    ProviderTarget(
        call_site="mistralai.chat.complete",
        module_paths=("mistralai.chat", "mistralai.client", "mistralai"),
        class_names=("Chat", "Mistral"),
        method_name="complete_async",
        is_async=True,
    ),
    ProviderTarget(
        call_site="mistralai.chat.stream",
        module_paths=("mistralai.chat", "mistralai.client", "mistralai"),
        class_names=("Chat", "Mistral"),
        method_name="stream",
        streaming=True,
    ),
    ProviderTarget(
        call_site="mistralai.chat.stream",
        module_paths=("mistralai.chat", "mistralai.client", "mistralai"),
        class_names=("Chat", "Mistral"),
        method_name="stream_async",
        is_async=True,
        streaming=True,
    ),
)

REPLAY_TARGETS = TARGETS

_patcher = ProviderPatcher(TARGETS)
_patched = False


def patch_mistral() -> bool:
    """Monkey-patch mistralai chat entry points (sync/async/streaming)."""
    global _patched
    if _patched:
        return True
    _patched = _patcher.patch()
    return _patched


def unpatch_mistral() -> None:
    global _patched
    _patcher.unpatch()
    _patched = False
