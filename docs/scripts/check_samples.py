#!/usr/bin/env python3
"""Run every code sample in the docs. CI fails if any sample breaks.

What it enforces:

1. Every ``docs/samples/*.py`` file is executed (offline: no keys, no network).
2. Every example file the docs embed from ``examples/`` is executed too (see ``EXAMPLES``).
3. Python code fences in the Markdown must come from those files via
   ``--8<-- "samples/x.py"``; a hand-written ```python fence fails the build unless the line
   above it is ``<!-- sample: skip: <reason> -->``.
4. Every ``agentreplay ...`` command in a ```bash fence must be a real subcommand and every
   ``--flag`` it uses must appear in that subcommand's ``--help``.

Usage (from the repo root, with the SDK and the optional framework extras installed)::

    python docs/scripts/check_samples.py
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Sequence

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"

# Embedded example files from examples/ -> the command that runs them.
EXAMPLES: Dict[str, List[str]] = {
    "examples/byo_agent/agent.py": [sys.executable, "-m", "examples.byo_agent.demo"],
    "examples/langchain_offline.py": [sys.executable, "examples/langchain_offline.py"],
    "examples/crewai_offline.py": [sys.executable, "examples/crewai_offline.py"],
}

FENCE = re.compile(r"^(?P<indent>\s*)```(?P<lang>[\w+-]*)[^\n]*\n(?P<body>.*?)^(?P=indent)```", re.S | re.M)
SKIP = re.compile(r"<!--\s*sample:\s*skip:\s*\S.*-->")
SNIPPET = re.compile(r'--8<--\s+"([^"]+)"')

# Docs pages that are generated at build time or are not authored here.
IGNORED_PAGES = {"reference/cli.md", "reference/http-api.md"}


def _env() -> Dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT), env.get("PYTHONPATH", "")]))
    env["SCARF_NO_ANALYTICS"] = "true"  # some frameworks phone home; keep the run offline
    env["DO_NOT_TRACK"] = "1"
    for key in [k for k in env if k.startswith("AGENTREPLAY_")]:
        del env[key]  # a developer's real key must never leak into a sample run
    return env


def _run(label: str, cmd: Sequence[str]) -> List[str]:
    proc = subprocess.run(
        list(cmd), cwd=ROOT, env=_env(), capture_output=True, text=True, timeout=180
    )
    if proc.returncode != 0:
        return [f"{label} failed (exit {proc.returncode}):\n{proc.stdout[-800:]}\n{proc.stderr[-1500:]}"]
    print(f"ok   {label}")
    return []


def _pages() -> List[Path]:
    return [
        p
        for p in sorted(DOCS.rglob("*.md"))
        if str(p.relative_to(DOCS)) not in IGNORED_PAGES
    ]


def check_markdown() -> List[str]:
    errors: List[str] = []
    embedded_examples = set()
    for page in _pages():
        text = page.read_text(encoding="utf-8")
        rel = page.relative_to(ROOT)
        for match in FENCE.finditer(text):
            lang, body = match["lang"], match["body"]
            line = text.count("\n", 0, match.start()) + 1
            if lang in {"python", "py"}:
                snippet = SNIPPET.search(body)
                above = text[: match.start()].rstrip().splitlines()[-1:] or [""]
                if snippet:
                    target = snippet.group(1)
                    if target.startswith("samples/"):
                        continue  # every file in docs/samples is executed below
                    if target in EXAMPLES:
                        embedded_examples.add(target)
                        continue
                    errors.append(f"{rel}:{line}: embeds {target!r}, which no check runs; add it to EXAMPLES")
                elif not SKIP.search(above[0]):
                    errors.append(
                        f"{rel}:{line}: inline Python fence. Move it to docs/samples/ and embed it with "
                        f'--8<-- "samples/<name>.py", or mark it with <!-- sample: skip: reason -->'
                    )
            elif lang in {"bash", "sh", "shell", "console"}:
                errors += _check_cli_lines(rel, line, body)
    return errors


def _check_cli_lines(rel: Path, line: int, body: str) -> List[str]:
    errors: List[str] = []
    for raw in body.splitlines():
        cmd = raw.strip().lstrip("$ ").split("#", 1)[0].strip()
        if not cmd.startswith("agentreplay "):
            continue
        tokens = cmd.split()[1:]
        subs: List[str] = []
        for tok in tokens:
            if re.fullmatch(r"[a-z][a-z-]*", tok) and len(subs) < 3:
                subs.append(tok)
            else:
                break
        flags = [t.split("=")[0] for t in tokens if t.startswith("--")]
        help_proc = None
        # Longest valid subcommand chain wins (e.g. "claude-code install", but not "claude-code foo").
        while subs:
            help_proc = subprocess.run(
                ["agentreplay", *subs, "--help"], capture_output=True, text=True, env=_env()
            )
            if help_proc.returncode == 0:
                break
            subs.pop()
        if help_proc is None or help_proc.returncode != 0:
            errors.append(f"{rel}:{line}: `{cmd}` is not a real agentreplay command")
            continue
        for flag in flags:
            if flag not in help_proc.stdout:
                errors.append(f"{rel}:{line}: `{cmd}` uses {flag}, not in `agentreplay {' '.join(subs)} --help`")
    return errors


def main() -> int:
    errors = check_markdown()
    for sample in sorted((DOCS / "samples").glob("*.py")):
        errors += _run(str(sample.relative_to(ROOT)), [sys.executable, str(sample)])
    for rel, cmd in EXAMPLES.items():
        errors += _run(rel, cmd)
    if errors:
        print("\nDocs sample check FAILED:\n", file=sys.stderr)
        print("\n\n".join(errors), file=sys.stderr)
        return 1
    print("\nAll docs samples passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
