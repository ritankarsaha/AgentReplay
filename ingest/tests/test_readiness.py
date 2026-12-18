from __future__ import annotations

import redis
import app.main as main


class _WorkingConnection:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def execute(self, _statement):
        return 1


class _BrokenConnection:
    async def __aenter__(self):
        raise RuntimeError("database unavailable")

    async def __aexit__(self, *_args):
        return None


class _WorkingRedis:
    def ping(self):
        return True

    def close(self):
        return None


async def test_readiness_checks_database_and_broker(client, monkeypatch):
    monkeypatch.setattr(main.engine, "connect", lambda: _WorkingConnection())
    monkeypatch.setattr(redis.Redis, "from_url", lambda *_args, **_kwargs: _WorkingRedis())

    response = await client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {"database": "ok", "broker": "ok"},
    }


async def test_readiness_fails_when_database_is_unavailable(client, monkeypatch):
    monkeypatch.setattr(main.engine, "connect", lambda: _BrokenConnection())
    monkeypatch.setattr(redis.Redis, "from_url", lambda *_args, **_kwargs: _WorkingRedis())

    response = await client.get("/readyz")

    assert response.status_code == 503
    assert response.json()["checks"] == {
        "database": "unavailable",
        "broker": "ok",
    }
