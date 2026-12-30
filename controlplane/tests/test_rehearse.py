
import sys

import pytest

from controlplane.scripts import rehearse


@pytest.mark.parametrize("runs", ["0", "-1"])
def test_rejects_nonpositive_run_counts(monkeypatch, runs):
    monkeypatch.setattr(
        sys,
        "argv",
        ["rehearse", "--runs", runs],
    )

    with pytest.raises(SystemExit) as exc_info:
        rehearse.main()

    assert exc_info.value.code == 2
