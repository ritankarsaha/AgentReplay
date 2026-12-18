import sys
from unittest.mock import MagicMock

import pytest

from controlplane.scripts import rehearse


@pytest.mark.parametrize("runs", ["0", "-1"])
def test_invalid_runs(monkeypatch, capsys, runs):
    monkeypatch.setattr(sys, "argv", ["rehearse", "--runs", runs])

    with pytest.raises(SystemExit) as error:
        rehearse.main()

    assert error.value.code == 2
    assert "--runs must be at least 1" in capsys.readouterr().err


def test_valid_run(monkeypatch):
    monkeypatch.setattr(
        sys, "argv",
        ["rehearse", "--mode", "replay", "--runs", "1"]
    )

    result = rehearse.DemoResult(
        spend={"calls": 0, "cost_usd": 0},
        cassette={"fallbacks": []}
    )

    mock_demo = MagicMock(return_value=result)

    monkeypatch.setattr(rehearse, "LocalIngest", MagicMock())
    monkeypatch.setattr(rehearse, "run_demo", mock_demo)

    assert rehearse.main() == 0
    mock_demo.assert_called_once()
