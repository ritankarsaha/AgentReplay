from __future__ import annotations

from .providers import ProviderPatcher, ProviderTarget

# Cohere's SDK ships `Client`/`AsyncClient` (and v2 `ClientV2`/`AsyncClientV2`)
# from a few re-export locations depending on version.
_SYNC_CLASSES = ("Client", "ClientV2")
_ASYNC_CLASSES = ("AsyncClient", "AsyncClientV2")
_MODULES = ("cohere.client", "cohere.client_v2", "cohere")

TARGETS = (
    ProviderTarget(
        call_site="cohere.chat",
        module_paths=_MODULES,
        class_names=_SYNC_CLASSES,
        method_name="chat",
    ),
    ProviderTarget(
        call_site="cohere.chat",
        module_paths=_MODULES,
        class_names=_ASYNC_CLASSES,
        method_name="chat",
        is_async=True,
    ),
    ProviderTarget(
        call_site="cohere.chat_stream",
        module_paths=_MODULES,
        class_names=_SYNC_CLASSES,
        method_name="chat_stream",
        streaming=True,
    ),
    ProviderTarget(
        call_site="cohere.chat_stream",
        module_paths=_MODULES,
        class_names=_ASYNC_CLASSES,
        method_name="chat_stream",
        is_async=True,
        streaming=True,
    ),
)

REPLAY_TARGETS = TARGETS

_patcher = ProviderPatcher(TARGETS)
_patched = False


def patch_cohere() -> bool:
    """Monkey-patch cohere chat entry points (sync/async/streaming)."""
    global _patched
    if _patched:
        return True
    _patched = _patcher.patch()
    return _patched


def unpatch_cohere() -> None:
    global _patched
    _patcher.unpatch()
    _patched = False
