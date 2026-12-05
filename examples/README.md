# Examples

Small runnable examples. Every example runs **offline** with a fake provider, and CI
executes each one via `tests/examples/` to prove it still works. No network or API
keys are needed.

| Example | Run | Expected output |
|---|---|---|
| `raw_openai/` | `python examples/raw_openai/main.py` | `ANSWER: Paris is the capital of France.` |

## Using a real provider

Set `USE_REAL_PROVIDER=1` and your API key, for example:

    USE_REAL_PROVIDER=1 OPENAI_API_KEY=sk-... python examples/raw_openai/main.py

## Run all example smoke tests

    pytest tests/examples -q

## Adding an example

1. Add `examples/<name>/main.py` that works with a fake provider by default.
2. Add `tests/examples/test_<name>.py` that runs it and asserts on the output.
3. Add a row to the table above.
