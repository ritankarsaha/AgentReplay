import sys

import pytest

from controlplane.scripts import credits


@pytest.mark.parametrize("budget", ["0", "-1", "nan", "inf", "-inf"])
def test_rejects_invalid_budget(monkeypatch, budget, tmp_path, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        ["credits", "--budget", budget, "--ledger", str(tmp_path / "missing.jsonl")],
    )

    with pytest.raises(SystemExit) as exc:
        credits.main()

    assert exc.value.code == 2
    assert "budget" in capsys.readouterr().err.lower()


@pytest.mark.parametrize("prior", ["-1", "nan", "inf", "-inf"])
def test_rejects_invalid_prior(monkeypatch, prior, tmp_path, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        ["credits", "--prior", prior, "--ledger", str(tmp_path / "missing.jsonl")],
    )

    with pytest.raises(SystemExit) as exc:
        credits.main()

    assert exc.value.code == 2
    assert "prior" in capsys.readouterr().err.lower()


def test_valid_budget_reports_percentage_and_remaining(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "credits",
            "--budget",
            "10",
            "--prior",
            "2",
            "--ledger",
            str(tmp_path / "missing.jsonl"),
        ],
    )

    assert credits.main() == 0

    output = capsys.readouterr().out
    assert "20.0%" in output
    assert "remaining $8.00" in output


def test_exceeding_threshold_returns_one(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "credits",
            "--budget",
            "10",
            "--prior",
            "7",
            "--ledger",
            str(tmp_path / "missing.jsonl"),
        ],
    )

    assert credits.main() == 1
    assert "OVER 60% of budget" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("argument", "value"),
    [
        ("--budget", "0"),
        ("--budget", "-1"),
        ("--budget", "nan"),
        ("--budget", "inf"),
        ("--budget", "-inf"),
        ("--prior", "-0.01"),
        ("--prior", "nan"),
        ("--prior", "inf"),
        ("--prior", "-inf"),
    ],
)
def test_rejects_invalid_budget_and_prior(monkeypatch, argument, value):
    monkeypatch.setattr(sys, "argv", ["credits", argument, value])

    with pytest.raises(SystemExit) as exc_info:
        credits.main()

    assert exc_info.value.code == 2


@pytest.mark.parametrize(
    ("prior", "expected_exit_code", "expects_warning"),
    [
        ("60", 0, False),
        ("60.01", 1, True),
    ],
)
def test_valid_budget_preserves_threshold_reporting(
    monkeypatch, capsys, prior, expected_exit_code, expects_warning
):
    monkeypatch.setattr(
        sys,
        "argv",
        ["credits", "--budget", "100", "--prior", prior],
    )
    monkeypatch.setattr(credits.ledger, "load", lambda _: [])

    assert credits.main() == expected_exit_code

    output = capsys.readouterr().out
    assert "of $100.00" in output
    assert ("OVER 60% of budget" in output) is expects_warning
