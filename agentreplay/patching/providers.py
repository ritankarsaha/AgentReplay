"""Shared machinery for provider-specific patches (Google GenAI, Bedrock, Mistral, Cohere).

Each provider adapter declares a handful of `ProviderTarget`s (SDK class +
method, its call-site name, sync/async/streaming) and this module turns them
into idempotent monkey-patches that share the same request/response
normalisation as the Anthropic/OpenAI patches. Replay (`replay/client.py`)
consumes the exact same targets so recording and offline replay agree on call
site names and request payloads.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional, Tuple, Type

from . import common


@dataclass(frozen=True)
class ProviderTarget:
    """One SDK entry point to patch.

    `module_paths`/`class_names` are candidate import locations — provider
    SDKs re-export the same resource class from several modules and have moved
    it between minor versions, so we resolve all existing candidates and patch
    each distinct class object once.
    """

    call_site: str
    module_paths: Tuple[str, ...]
    class_names: Tuple[str, ...]
    method_name: str
    is_async: bool = False
    streaming: bool = False
    positional_names: Tuple[str, ...] = ()
    request_normalizer: Optional[Callable[[tuple, dict], dict]] = None
    response_normalizer: Optional[Callable[[Any, bool], Any]] = None

    def build_request(self, args: tuple, kwargs: dict) -> dict:
        if self.request_normalizer is not None:
            return self.request_normalizer(args, kwargs)
        return common.build_call_payload(args, kwargs, self.positional_names)


def resolve_target_classes(target: ProviderTarget) -> Iterator[Tuple[type, Any]]:
    """Yield `(class, current_method)` for every importable, callable target.

    Missing optional SDKs are skipped (`ImportError`), same contract as the
    older single-provider patches.
    """
    seen = set()
    for module_path in target.module_paths:
        try:
            module = importlib.import_module(module_path)
        except ImportError:
            continue
        for class_name in target.class_names:
            cls = getattr(module, class_name, None)
            if not isinstance(cls, type) or id(cls) in seen:
                continue
            current = getattr(cls, target.method_name, None)
            if current is None or isinstance(current, property) or not callable(current):
                continue
            seen.add(id(cls))
            yield cls, current


class ProviderPatcher:
    def __init__(self, targets: Tuple[ProviderTarget, ...]) -> None:
        self.targets = targets
        self._saved = []
        self.patched = False

    def patch(self) -> bool:
        if self.patched:
            # A test harness may have reset the module-level `_patched` flag
            # without restoring classes (e.g. swapped in a fake SDK module);
            # re-resolve targets against the currently importable classes.
            self.unpatch()
        seen = set()
        for target in self.targets:
            for cls, original in resolve_target_classes(target):
                key = (id(cls), target.method_name)
                if key in seen:
                    continue
                seen.add(key)
                wrap = common.wrap_async_create if target.is_async else common.wrap_sync_create
                wrapper = wrap(
                    target.call_site,
                    original,
                    streaming=target.streaming,
                    positional_names=target.positional_names,
                    request_normalizer=target.request_normalizer,
                    response_normalizer=target.response_normalizer,
                )
                self._saved.append((cls, target.method_name, original))
                setattr(cls, target.method_name, wrapper)
        self.patched = bool(self._saved)
        return self.patched

    def unpatch(self) -> None:
        for cls, method_name, original in self._saved:
            setattr(cls, method_name, original)
        self._saved.clear()
        self.patched = False
