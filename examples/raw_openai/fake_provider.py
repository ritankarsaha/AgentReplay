"""Deterministic fake that mimics the shape of an OpenAI chat completion."""
from types import SimpleNamespace


class FakeOpenAI:
    def __init__(self, canned_reply: str = "Paris is the capital of France."):
        self._reply = canned_reply
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, *, model, messages, **kwargs):
        self.calls.append({"model": model, "messages": messages})
        msg = SimpleNamespace(role="assistant", content=self._reply)
        return SimpleNamespace(
            id="fake-001", model=model, choices=[SimpleNamespace(message=msg, index=0)]
        )