from __future__ import annotations

from .providers import ProviderPatcher, ProviderTarget

# google-genai exposes sync (`Models`) and async (`AsyncModels`) resources.
# `generate_content_stream` returns an iterator/async iterator, recorded as a
# streaming placeholder like the other providers (full chunk replay is #30).
TARGETS = (
    ProviderTarget(
        call_site="google.genai.models.generate_content",
        module_paths=("google.genai.models", "google.genai"),
        class_names=("Models",),
        method_name="generate_content",
        positional_names=("model", "contents"),
    ),
    ProviderTarget(
        call_site="google.genai.models.generate_content",
        module_paths=("google.genai.models", "google.genai"),
        class_names=("AsyncModels",),
        method_name="generate_content",
        is_async=True,
        positional_names=("model", "contents"),
    ),
    ProviderTarget(
        call_site="google.genai.models.generate_content_stream",
        module_paths=("google.genai.models", "google.genai"),
        class_names=("Models",),
        method_name="generate_content_stream",
        streaming=True,
        positional_names=("model", "contents"),
    ),
    ProviderTarget(
        call_site="google.genai.models.generate_content_stream",
        module_paths=("google.genai.models", "google.genai"),
        class_names=("AsyncModels",),
        method_name="generate_content_stream",
        is_async=True,
        streaming=True,
        positional_names=("model", "contents"),
    ),
)

REPLAY_TARGETS = TARGETS

_patcher = ProviderPatcher(TARGETS)
_patched = False


def patch_google_genai() -> bool:
    """Monkey-patch `google.genai` `Models`/`AsyncModels` entry points.

    Idempotent. No-op returning False if `google-genai` isn't installed.
    """
    global _patched
    if _patched:
        return True
    _patched = _patcher.patch()
    return _patched


def unpatch_google_genai() -> None:
    """Restore the original google-genai methods. Mainly for tests."""
    global _patched
    _patcher.unpatch()
    _patched = False
