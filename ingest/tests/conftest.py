from __future__ import annotations

import asyncio
import math
import time
from typing import Any, AsyncIterator, Optional

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.db import Base, get_db, make_session_factory
from app.deps import get_rate_limiter, get_spend_guard
from app.main import app
from app.models import Project
from app.rate_limit import SLIDING_WINDOW_MULTI_LUA, RedisRateLimiter
from app.security import hash_api_key
from app.spend import (
    GET_SPEND_LUA,
    GET_UNPRICED_LUA,
    RESERVE_SPEND_LUA,
    SETTLE_SPEND_LUA,
    DailySpendGuard,
)


class FakeAsyncRedis:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._zsets: dict[str, dict[str, float]] = {}
        self._hashes: dict[str, dict[str, str]] = {}
        self._expires: dict[str, float] = {}
        self._now_ms_override: Optional[int] = None

    def _now_ms(self) -> int:
        if self._now_ms_override is not None:
            return self._now_ms_override
        return int(time.time() * 1000)

    def _purge_expired(self, key: str, now_ms: int) -> None:
        exp = self._expires.get(key)
        if exp is not None and now_ms >= exp:
            self._zsets.pop(key, None)
            self._hashes.pop(key, None)
            self._expires.pop(key, None)

    def register_script(self, script_text: str):
        redis_ref = self

        class _Script:
            async def __call__(self, *, keys: list[str], args: list[Any]):
                async with redis_ref._lock:
                    now_ms = redis_ref._now_ms()
                    for k in keys:
                        redis_ref._purge_expired(k, now_ms)

                    if script_text == SLIDING_WINDOW_MULTI_LUA:
                        member_id = str(args[0])
                        denied_idx = 0
                        max_retry_ms = 0
                        for idx, key in enumerate(keys, start=1):
                            window_ms = int(args[1 + (idx - 1) * 2])
                            limit = int(args[2 + (idx - 1) * 2])
                            if limit <= 0:
                                if denied_idx == 0:
                                    denied_idx = idx
                                if window_ms > max_retry_ms:
                                    max_retry_ms = window_ms
                                continue
                            zset = redis_ref._zsets.setdefault(key, {})
                            window_start = now_ms - window_ms
                            expired = [m for m, s in zset.items() if s <= window_start]
                            for m in expired:
                                del zset[m]
                            if len(zset) >= limit:
                                oldest_score = min(zset.values())
                                retry_ms = max(1, int((oldest_score + window_ms) - now_ms))
                                redis_ref._expires[key] = now_ms + window_ms
                                if denied_idx == 0:
                                    denied_idx = idx
                                if retry_ms > max_retry_ms:
                                    max_retry_ms = retry_ms
                        if denied_idx > 0:
                            return [0, denied_idx, max_retry_ms]
                        for idx, key in enumerate(keys, start=1):
                            window_ms = int(args[1 + (idx - 1) * 2])
                            zset = redis_ref._zsets.setdefault(key, {})
                            zset[f"{now_ms}:{member_id}:{idx}"] = float(now_ms)
                            redis_ref._expires[key] = now_ms + window_ms
                        return [1, 0, 0]

                    if script_text == RESERVE_SPEND_LUA:
                        key = keys[0]
                        cap = int(args[0])
                        reserve = int(args[1])
                        ttl_sec = int(args[2])
                        is_unpriced = int(args[3])
                        unpriced_cap = int(args[4])
                        now_sec = now_ms // 1000
                        day_index = now_sec // 86400
                        day_field = str(day_index)
                        unpriced_field = f"unpriced:{day_field}"
                        retry_after = max(1, ((day_index + 1) * 86400) - now_sec)
                        h = redis_ref._hashes.setdefault(key, {})
                        current = int(h.get(day_field, "0"))
                        if cap <= 0 or current >= cap or (current + reserve) > cap:
                            return [0, current, retry_after, 0]
                        if is_unpriced == 1:
                            unpriced_cur = int(h.get(unpriced_field, "0"))
                            if unpriced_cap <= 0 or unpriced_cur >= unpriced_cap:
                                return [0, unpriced_cur, retry_after, 1]
                            h[unpriced_field] = str(unpriced_cur + 1)
                        updated = current + reserve
                        h[day_field] = str(updated)
                        redis_ref._expires[key] = now_ms + ttl_sec * 1000
                        return [1, updated, day_index, 0]

                    if script_text == SETTLE_SPEND_LUA:
                        key = keys[0]
                        day_field = str(args[0])
                        reserved = int(args[1])
                        actual = int(args[2])
                        ttl_sec = int(args[3])
                        was_unpriced = int(args[4])
                        keep_unpriced = int(args[5])
                        h = redis_ref._hashes.setdefault(key, {})
                        current = int(h.get(day_field, "0"))
                        updated = max(0, current + (actual - reserved))
                        h[day_field] = str(updated)
                        if was_unpriced == 1 and keep_unpriced == 0:
                            unpriced_field = f"unpriced:{day_field}"
                            u_cur = int(h.get(unpriced_field, "0"))
                            h[unpriced_field] = str(max(0, u_cur - 1))
                        redis_ref._expires[key] = now_ms + ttl_sec * 1000
                        return updated

                    if script_text == GET_SPEND_LUA:
                        key = keys[0]
                        day_index = (now_ms // 1000) // 86400
                        h = redis_ref._hashes.get(key, {})
                        return int(h.get(str(day_index), "0"))

                    if script_text == GET_UNPRICED_LUA:
                        key = keys[0]
                        day_index = (now_ms // 1000) // 86400
                        h = redis_ref._hashes.get(key, {})
                        return int(h.get(f"unpriced:{day_index}", "0"))

                    raise NotImplementedError("Unsupported Lua script in FakeAsyncRedis")

        return _Script()

    async def scan(self, cursor: int = 0, match: Optional[str] = None, count: int = 500):
        all_keys = list(set(self._zsets.keys()) | set(self._hashes.keys()))
        if match and match.endswith("*"):
            prefix = match[:-1]
            all_keys = [k for k in all_keys if k.startswith(prefix)]
        return 0, all_keys

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self._zsets or key in self._hashes:
                removed += 1
            self._zsets.pop(key, None)
            self._hashes.pop(key, None)
            self._expires.pop(key, None)
        return removed

    async def aclose(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _isolate_settings_from_real_env_file(monkeypatch):

    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("AGENTREPLAY_INGEST_VIEWER_SERVICE_TOKEN", VIEWER_TOKEN)

TEST_API_KEY = "test-api-key"
TEST_PROJECT_ID = "test-project"
OTHER_API_KEY = "other-api-key"
OTHER_PROJECT_ID = "other-project"
OWNER_EMAIL = "owner@example.com"
VIEWER_TOKEN = "test-viewer-token"


@pytest_asyncio.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    """An AsyncClient against the FastAPI app, backed by an isolated in-memory SQLite db.

    Seeds two projects (TEST_* and OTHER_*) so cross-tenant isolation can be tested.
    """
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = make_session_factory(engine)

    async def _get_db():
        async with session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    fake_redis = FakeAsyncRedis()
    test_limiter = RedisRateLimiter(redis_client=fake_redis)
    test_spend_guard = DailySpendGuard(redis_client=fake_redis)

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_rate_limiter] = lambda: test_limiter
    app.dependency_overrides[get_spend_guard] = lambda: test_spend_guard

    async with session_factory() as session:
        session.add(Project(id=TEST_PROJECT_ID, name="Test Project", api_key_hash=hash_api_key(TEST_API_KEY), owner_email=OWNER_EMAIL))
        session.add(Project(id=OTHER_PROJECT_ID, name="Other Project", api_key_hash=hash_api_key(OTHER_API_KEY), owner_email="other@example.com"))
        await session.commit()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac

    app.dependency_overrides.clear()
    await engine.dispose()


def auth_headers(api_key: str = TEST_API_KEY) -> dict:
    return {"Authorization": f"Bearer {api_key}"}


def viewer_headers(email: str = OWNER_EMAIL, project_id: str | None = None) -> dict:
    headers = {"Authorization": f"Bearer {VIEWER_TOKEN}", "X-Viewer-Email": email}
    if project_id:
        headers["X-Project-Id"] = project_id
    return headers
