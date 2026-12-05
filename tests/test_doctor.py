from __future__ import annotations

import httpx

from agentreplay.cli import main
from agentreplay.doctor import run_doctor


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _happy(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/healthz":
        return httpx.Response(200, json={"status": "ok"})
    if request.url.path == "/v1/runs":
        return httpx.Response(200, json={"runs": []})
    if request.url.path == "/v1/spans":
        assert request.headers["authorization"] == "Bearer ar_testkey_12345"
        return httpx.Response(202, json={"accepted": 1})
    return httpx.Response(404)


def test_doctor_all_green():
    checks = run_doctor(endpoint="http://x", api_key="ar_testkey_12345", client=_client(_happy))
    assert [c.ok for c in checks] == [True, True, True, True]


def test_doctor_without_key(monkeypatch):
    monkeypatch.delenv("AGENTREPLAY_API_KEY", raising=False)
    checks = run_doctor(endpoint="http://x")
    assert len(checks) == 1 and not checks[0].ok


def test_doctor_rejected_key_stops_before_sending():
    def handler(request):
        if request.url.path == "/healthz":
            return httpx.Response(200)
        return httpx.Response(401)

    checks = run_doctor(endpoint="http://x", api_key="ar_bad_key_12345", client=_client(handler))
    assert [c.name for c in checks][-1] == "API key accepted"
    assert not checks[-1].ok


def test_doctor_unreachable_endpoint():
    def handler(request):
        raise httpx.ConnectError("boom")

    checks = run_doctor(endpoint="http://x", api_key="ar_testkey_12345", client=_client(handler))
    assert not checks[-1].ok and "boom" in checks[-1].detail


def test_cli_doctor_exit_code(monkeypatch, capsys):
    monkeypatch.delenv("AGENTREPLAY_API_KEY", raising=False)
    assert main(["doctor"]) == 1
    assert "AGENTREPLAY_API_KEY" in capsys.readouterr().out


def test_detect_frameworks_reports_installed_libraries():
    from agentreplay.doctor import detect_frameworks

    names = {c.name for c in detect_frameworks()}
    assert "Anthropic SDK" in names  # a dev dependency of this repo


def test_check_entrypoint_validates_importability_and_arity(tmp_path, monkeypatch):
    from agentreplay.doctor import check_entrypoint

    (tmp_path / "myagent_ok.py").write_text("def run():\n    pass\ndef run_with(x):\n    pass\ndef bad(a, b):\n    pass\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    assert check_entrypoint("myagent_ok:run").ok
    assert "recorded input" in check_entrypoint("myagent_ok:run_with").detail
    too_many = check_entrypoint("myagent_ok:bad")
    assert not too_many.ok and "at most one" in too_many.detail
    assert not check_entrypoint("nope_missing:run").ok
    assert not check_entrypoint("no-colon").ok
    (tmp_path / "explodes.py").write_text("raise RuntimeError('boom at import')\n")
    exploded = check_entrypoint("explodes:run")
    assert not exploded.ok and "boom at import" in exploded.detail

def test_doctor_network_error_on_auth_check(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        raise httpx.ReadTimeout("auth timed out", request=request)

    checks = run_doctor(endpoint="http://x", api_key="ar_testkey_12345", client=_client(handler))
    assert [c.name for c in checks] == ["API key", "Endpoint reachable", "API key accepted"]
    assert [c.ok for c in checks] == [True, True, False]
    assert "auth timed out" in checks[-1].detail

    monkeypatch.setenv("AGENTREPLAY_API_KEY", "ar_testkey_12345")
    fake_client = _client(handler)
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: fake_client)
    assert main(["doctor", "--endpoint", "http://x"]) == 1
    out = capsys.readouterr().out
    assert "FAIL  API key accepted" in out


def test_doctor_network_error_on_span_post(monkeypatch, capsys):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v1/runs":
            return httpx.Response(200, json={"runs": []})
        raise httpx.ReadTimeout("ingest timed out", request=request)

    checks = run_doctor(endpoint="http://x", api_key="ar_testkey_12345", client=_client(handler))
    assert [c.name for c in checks] == [
        "API key",
        "Endpoint reachable",
        "API key accepted",
        "Test span ingested",
    ]
    assert [c.ok for c in checks] == [True, True, True, False]
    assert "ingest timed out" in checks[-1].detail

    monkeypatch.setenv("AGENTREPLAY_API_KEY", "ar_testkey_12345")
    fake_client = _client(handler)
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: fake_client)
    assert main(["doctor", "--endpoint", "http://x"]) == 1
    out = capsys.readouterr().out
    assert "FAIL  Test span ingested" in out