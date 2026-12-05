"""Every example in examples/gallery must run offline and keep printing what examples/README.md says.

Each example runs in a SUBPROCESS with a minimal environment (no API keys, no proxy settings) under
tests/_netguard.py, which blocks every outbound socket path and counts attempts. A swallowed
telemetry thread or exporter flush therefore fails the test just like a crash would.

Set AGENTREPLAY_REQUIRE_EXAMPLES=1 (CI does, where the frameworks are installed) to turn "framework
not installed" from a skip into a failure, so an example can never silently stop being tested.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Dict, List, NamedTuple

import pytest

REPO = Path(__file__).resolve().parent.parent
GALLERY = REPO / "examples" / "gallery"
README = REPO / "examples" / "README.md"
NETGUARD = REPO / "tests" / "_netguard.py"
ANSWER = "Order A1 has shipped."


class Example(NamedTuple):
    module: str
    needs: List[str]  # importable names; a missing one skips (or fails, with REQUIRE)
    spans: List[str]  # the expected recorded timeline, indentation = nesting. Written by hand.


EXAMPLES = [
    Example("anthropic_raw", ["anthropic"], ["llm   anthropic.messages.create", "tool  lookup_order", "llm   anthropic.messages.create"]),
    Example("openai_raw", ["openai"], ["llm   openai.chat.completions.create", "tool  lookup_order", "llm   openai.chat.completions.create"]),
    Example("langchain_tools", ["langchain_core", "openai"], ["llm   openai.chat.completions.create", "tool  lookup_order", "llm   openai.chat.completions.create"]),
    Example(
        "langgraph_graph",
        ["langgraph", "langchain_core", "openai"],
        [
            "node  plan",
            "  llm   openai.chat.completions.create",
            "node  tools",
            "  tool  lookup_order",
            "node  respond",
            "  llm   openai.chat.completions.create",
        ],
    ),
    Example("crewai_crew", ["crewai", "litellm"], ["llm   litellm.completion", "tool  lookup_order", "llm   litellm.completion"]),
    Example("litellm_completion", ["litellm"], ["llm   litellm.completion", "tool  lookup_order", "llm   litellm.completion"]),
    Example("openai_agents", ["agents", "openai"], ["llm   openai.chat.completions.create", "tool  lookup_order", "llm   openai.chat.completions.create"]),
]


def _expected_blocks() -> Dict[str, str]:
    text = README.read_text()
    return {m.group(1): m.group(2) for m in re.finditer(r"<!-- expected: (\w+) -->\n```text\n(.*?)\n```", text, re.S)}


def _clean_env(home: Path) -> Dict[str, str]:
    """Nothing the example could use to reach a provider: no keys, no proxies, no config."""
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "PYTHONPATH": str(REPO),
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def _run(module: str, home: Path, env_extra: Dict[str, str] | None = None):
    env = {**_clean_env(home), **(env_extra or {})}
    return subprocess.run(
        [sys.executable, str(NETGUARD), module], capture_output=True, text=True, cwd=REPO, env=env, timeout=300
    )


def _require(example: Example) -> None:
    missing = [n for n in example.needs if importlib.util.find_spec(n) is None]
    if not missing:
        return
    msg = f"{example.module}: {', '.join(missing)} not installed"
    if os.environ.get("AGENTREPLAY_REQUIRE_EXAMPLES") == "1":
        pytest.fail(msg + " (AGENTREPLAY_REQUIRE_EXAMPLES=1: a CI job must install every example's framework)")
    pytest.skip(msg)


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda e: e.module)
def test_example_runs_offline_and_matches_readme(example, tmp_path):
    _require(example)
    proc = _run(f"examples.gallery.{example.module}", tmp_path)

    assert proc.returncode == 0, f"{example.module} failed:\n{proc.stdout}\n{proc.stderr}"
    assert "Traceback" not in proc.stderr, proc.stderr
    # The guard blocks AND counts: this catches attempts that library code swallowed.
    assert "NETWORK_ATTEMPTS=0 []" in proc.stderr, f"{example.module} tried to use the network:\n{proc.stderr}"

    stdout = proc.stdout.rstrip("\n")
    assert stdout == _expected_blocks()[example.module], "output differs from examples/README.md"

    lines = stdout.splitlines()
    assert lines[0] == f"recorded run  -> {ANSWER}"
    start = lines.index("spans:") + 1
    end = next(i for i, line in enumerate(lines) if line.startswith("replayed run"))
    assert [line[2:] for line in lines[start:end]] == example.spans  # structure, not just text
    # Replay must reproduce the answer WITHOUT the model or the tool: the point of the product.
    assert lines[end] == f"replayed run  -> {ANSWER} (0 live model calls, 0 tool executions)"


def test_gallery_files_registry_and_readme_agree():
    on_disk = {p.stem for p in GALLERY.glob("*.py") if not p.name.startswith("_")}
    registered = {e.module for e in EXAMPLES}
    documented = set(_expected_blocks())
    linked = set(re.findall(r"\(gallery/(\w+)\.py\)", README.read_text()))
    assert on_disk == registered == documented == linked, (
        f"files={sorted(on_disk)} registry={sorted(registered)} readme-output={sorted(documented)} readme-table={sorted(linked)}"
    )


def test_every_example_marks_its_agentreplay_lines():
    """The README promises `# <-- agentreplay` marks the only AgentReplay code in each file."""
    for example in EXAMPLES:
        assert "# <-- agentreplay" in (GALLERY / f"{example.module}.py").read_text(), example.module


def test_netguard_catches_a_swallowed_connection_attempt(tmp_path):
    """The guard is the proof behind 'runs without network access', so prove the guard works."""
    sneaky = tmp_path / "sneaky_example.py"
    sneaky.write_text(
        textwrap.dedent(
            """
            import socket
            try:
                socket.create_connection(("example.com", 80), timeout=1)   # swallowed, like a telemetry thread
            except OSError:
                pass
            print("looks fine")
            """
        )
    )
    proc = subprocess.run(
        [sys.executable, str(NETGUARD), "sneaky_example"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={**_clean_env(tmp_path), "PYTHONPATH": str(tmp_path)},
        timeout=60,
    )
    assert proc.returncode == 0 and "looks fine" in proc.stdout  # the module itself did not fail...
    assert "NETWORK_ATTEMPTS=1" in proc.stderr  # ...but the attempt was still caught


def test_clean_environment_carries_no_credentials(tmp_path):
    env = _clean_env(tmp_path)
    assert not [k for k in env if "KEY" in k or "TOKEN" in k or "PROXY" in k.upper()]
