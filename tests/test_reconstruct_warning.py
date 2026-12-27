import pytest

from agentreplay.replay import reconstruct


def test_failed_reconstruction_warns_and_returns_raw_dict(monkeypatch):
    def broken(output):
        raise ValueError("private recorded text")

    monkeypatch.setitem(reconstruct._RECONSTRUCTORS, "fake.create", broken)
    payload = {"id": "abc"}

    with pytest.warns(RuntimeWarning, match=r"fake\.create.*ValueError") as caught:
        result = reconstruct.reconstruct_response("fake.create", payload)

    assert result is payload
    assert "private recorded text" not in str(caught[0].message)
