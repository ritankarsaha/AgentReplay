"""Issue #104 guard: extras must be ranges, not bare floors."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"

RANGED_DEPS = ("langchain-core", "langgraph")


@pytest.fixture(scope="module")
def pyproject_text():
    if not PYPROJECT.exists():
        pytest.skip("pyproject.toml not found next to tests/")
    return PYPROJECT.read_text(encoding="utf-8")


@pytest.mark.parametrize("dep", RANGED_DEPS)
def test_extra_version_spec_is_upper_bounded(pyproject_text, dep):
    pat = '"' + re.escape(dep) + r'([><=~][^"]*)"'
    specs = re.findall(pat, pyproject_text)
    assert specs, dep + " has no version spec in pyproject.toml"
    for spec in specs:
        assert "<" in spec, (
            dep + spec + " has no upper bound; issue #104 requires "
            "ranges, not floors Dependabot can raise"
        )
