"""Minimal OpenAI-style agent run.

Uses a fake client by default. Set USE_REAL_PROVIDER=1 and OPENAI_API_KEY to call the real API.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))


def get_client():
    if os.environ.get("USE_REAL_PROVIDER") == "1":
        from openai import OpenAI  # imported lazily so CI doesn't need it
        return OpenAI()
    from fake_provider import FakeOpenAI
    return FakeOpenAI()


def run_agent(client, question: str) -> str:
    resp = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": question}],
    )
    return resp.choices[0].message.content


def main() -> int:
    client = get_client()

    answer = run_agent(client, "What is the capital of France?")
    print(f"ANSWER: {answer}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
