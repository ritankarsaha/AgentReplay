# Provider capability matrix

`agentreplay.init()` patches the SDK classes/modules below when they are
installed. No extra package is required for providers you don't use — each
adapter is imported lazily and returns a no-op if its SDK is absent.

| Provider | SDK extra | Entry points patched | Sync | Async | Streaming | Replay |
|---|---|---|---|---|---|---|
| Anthropic | `agentreplay[anthropic]` | `messages.create` | yes | yes | placeholder | strict |
| OpenAI-compatible | `agentreplay[openai]` | `chat.completions.create`, `responses.create` | yes | yes | placeholder | strict |
| Google GenAI | `agentreplay[google-genai]` | `models.generate_content`, `models.generate_content_stream` | yes | yes | placeholder | strict (non-streaming) |
| AWS Bedrock | `agentreplay[bedrock]` | runtime `InvokeModel`, `Converse`, streaming variants | yes | yes (aiobotocore) | placeholder | strict (non-streaming) |
| Mistral | `agentreplay[mistral]` | `chat.complete`, `chat.stream` | yes | yes | placeholder | strict (non-streaming) |
| Cohere | `agentreplay[cohere]` | `chat`, `chat_stream` | yes | yes | placeholder | strict (non-streaming) |
| LiteLLM | `agentreplay[litellm]` | `completion`, `acompletion` | yes | yes | placeholder | strict |

Notes:

- **Streaming** calls are recorded as a `{"streaming": true}` placeholder in
  v1 (full chunk capture/replay is tracked in #30). Replay refuses streaming
  call sites with a clear `ReplayError` instead of making a live call.
- **Strict replay** matches a replay-time request against the recorded request
  by fingerprint over the shared normalised payload (provider + args), so a
  changed prompt diverges instead of silently receiving an old response.
- **Bedrock** is patched at botocore/aiobotocore's `_make_api_call` dispatch
  for the `bedrock-runtime` service only; other AWS services pass through
  untouched.
- Recording and replay both use the same request/response normaliser
  (`agentreplay/patching/common.py`), so provider-specific response objects
  (Pydantic models, dicts, Bedrock's JSON/bytes `body`) are stored as plain
  JSON and reconstructed on replay when the SDK is installed.
- Contract tests use fake modules/servers only — no live provider keys in CI.
