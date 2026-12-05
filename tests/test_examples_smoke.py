"""Offline smoke tests for runnable scripts in `examples/`."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_langchain_offline_example_runs() -> None:
    pytest.importorskip("langchain_core")

    script = REPO_ROOT / "examples" / "langchain_offline.py"
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, f"stderr:\n{result.stderr}\nstdout:\n{result.stdout}"
    assert "Live output: Order ORD-42: shipped" in result.stdout
    assert "Recorded tool spans: ['lookup_order_status']" in result.stdout
    assert "Replay output: Order ORD-42: shipped (live calls during replay: 0)" in result.stdout