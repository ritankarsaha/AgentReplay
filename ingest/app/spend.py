from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any, Optional

from fastapi import HTTPException, status
from redis.exceptions import RedisError

from .config import Settings, get_settings
from .redis_client import RedisClientPool

MICRO_USD_PER_USD = 1_000_000
SPEND_TTL_SECONDS = 172_800

RESERVE_SPEND_LUA = """
local key = KEYS[1]
local cap = tonumber(ARGV[1])
local reserve = tonumber(ARGV[2])
local ttl_sec = tonumber(ARGV[3])
local is_unpriced = tonumber(ARGV[4])
local unpriced_cap = tonumber(ARGV[5])

local t = redis.call("TIME")
local now_sec = tonumber(t[1])
local day_index = math.floor(now_sec / 86400)
local day_field = tostring(day_index)
local unpriced_field = "unpriced:" .. day_field
local retry_after = math.max(1, ((day_index + 1) * 86400) - now_sec)

local current = tonumber(redis.call("HGET", key, day_field) or "0")

if cap <= 0 or current >= cap or (current + reserve) > cap then
    return {0, current, retry_after, 0}
end

if is_unpriced == 1 then
    local unpriced_cur = tonumber(redis.call("HGET", key, unpriced_field) or "0")
    if unpriced_cap <= 0 or unpriced_cur >= unpriced_cap then
        return {0, unpriced_cur, retry_after, 1}
    end
    redis.call("HINCRBY", key, unpriced_field, 1)
end

local updated = redis.call("HINCRBY", key, day_field, reserve)
redis.call("EXPIRE", key, ttl_sec)
return {1, updated, day_index, 0}
"""

SETTLE_SPEND_LUA = """
local key = KEYS[1]
local day_field = ARGV[1]
local reserved = tonumber(ARGV[2])
local actual = tonumber(ARGV[3])
local ttl_sec = tonumber(ARGV[4])
local was_unpriced = tonumber(ARGV[5])
local keep_unpriced = tonumber(ARGV[6])

local current = tonumber(redis.call("HGET", key, day_field) or "0")
local delta = actual - reserved
local updated = math.max(0, current + delta)
redis.call("HSET", key, day_field, tostring(updated))

if was_unpriced == 1 and keep_unpriced == 0 then
    local unpriced_field = "unpriced:" .. day_field
    local u_cur = tonumber(redis.call("HGET", key, unpriced_field) or "0")
    redis.call("HSET", key, unpriced_field, tostring(math.max(0, u_cur - 1)))
end

redis.call("EXPIRE", key, ttl_sec)
return updated
"""

GET_SPEND_LUA = """
local key = KEYS[1]
local t = redis.call("TIME")
local day_index = math.floor(tonumber(t[1]) / 86400)
return tonumber(redis.call("HGET", key, tostring(day_index)) or "0")
"""

GET_UNPRICED_LUA = """
local key = KEYS[1]
local t = redis.call("TIME")
local day_index = math.floor(tonumber(t[1]) / 86400)
return tonumber(redis.call("HGET", key, "unpriced:" .. tostring(day_index)) or "0")
"""


class SpendExceededError(Exception):
    def __init__(self, *, cap_usd: float, spent_usd: float, retry_after_seconds: int) -> None:
        self.cap_usd = cap_usd
        self.spent_usd = spent_usd
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        super().__init__(
            f"Daily LLM spend cap exceeded (${self.spent_usd:.6f} / ${self.cap_usd:.6f} USD)"
        )


class UnpricedCallLimitExceededError(Exception):
    def __init__(self, *, cap_calls: int, used_calls: int, retry_after_seconds: int) -> None:
        self.cap_calls = cap_calls
        self.used_calls = used_calls
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        super().__init__(
            f"Daily unpriced LLM call cap exceeded ({self.used_calls} / {self.cap_calls} calls)"
        )


class UnpricedModelError(Exception):
    def __init__(self, model: str) -> None:
        self.model = model
        super().__init__(f"No pricing configured for model '{model}'")


class SpendUnavailableError(Exception):
    pass


@dataclass
class SpendReservation:
    project_id: str
    day_index: int
    reserved_microusd: int
    is_unpriced: bool = False
    bypassed: bool = False
    settled: bool = False


def usd_to_microusd(amount_usd: float) -> int:
    if amount_usd <= 0:
        return 0
    return int(round(amount_usd * MICRO_USD_PER_USD))


def microusd_to_usd(amount_microusd: int) -> float:
    return round(amount_microusd / MICRO_USD_PER_USD, 6)


def spend_error_to_http(exc: Exception) -> HTTPException:
    if isinstance(exc, SpendExceededError):
        return HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"Daily LLM spend cap exceeded (${exc.cap_usd:.4f} USD/day)",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )
    if isinstance(exc, UnpricedCallLimitExceededError):
        return HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"Daily unpriced LLM call cap exceeded ({exc.cap_calls} calls/day)",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )
    if isinstance(exc, UnpricedModelError):
        return HTTPException(
            status.HTTP_403_FORBIDDEN,
            str(exc),
        )
    return HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "Spend protection service unavailable",
        headers={"Retry-After": "5"},
    )


class DailySpendGuard:
    def __init__(
        self,
        *,
        redis_url: Optional[str] = None,
        redis_client: Optional[Any] = None,
        socket_timeout: Optional[float] = None,
    ) -> None:
        self._pool = RedisClientPool(
            redis_url=redis_url,
            redis_client=redis_client,
            socket_timeout=socket_timeout,
        )

    def _key(self, project_id: str, settings: Settings) -> str:
        prefix = settings.rate_limit_redis_prefix.strip(":")
        return f"{prefix}:spend:proj:{project_id}" if prefix else f"spend:proj:{project_id}"

    async def reserve(
        self,
        *,
        project_id: str,
        cap_usd: float,
        reserve_usd: float = 0.0,
        is_unpriced: bool = False,
        unpriced_call_cap: Optional[int] = None,
        model: Optional[str] = None,
        settings: Optional[Settings] = None,
    ) -> SpendReservation:
        cfg = settings or get_settings()
        if is_unpriced and cfg.llm_unpriced_model_policy == "block":
            raise UnpricedModelError(model or "unknown")
        effective_unpriced_cap = (
            cfg.llm_daily_unpriced_call_cap if unpriced_call_cap is None else int(unpriced_call_cap)
        )
        cap_micro = usd_to_microusd(cap_usd)
        reserve_micro = usd_to_microusd(reserve_usd)
        key = self._key(project_id, cfg)

        try:
            client = self._pool.get_client(cfg)
            script = client.register_script(RESERVE_SPEND_LUA)
            result = await script(
                keys=[key],
                args=[
                    cap_micro,
                    reserve_micro,
                    SPEND_TTL_SECONDS,
                    1 if is_unpriced else 0,
                    max(0, effective_unpriced_cap),
                ],
            )
            allowed = int(result[0])
            val = int(result[1])
            third = int(result[2])
            reason = int(result[3]) if len(result) > 3 else 0
        except (RedisError, OSError, TimeoutError) as exc:
            print(
                f"agentreplay-ingest: redis spend guard error ({cfg.rate_limit_failure_policy}): {exc}",
                file=sys.stderr,
            )
            if cfg.rate_limit_failure_policy == "fail_open":
                return SpendReservation(
                    project_id=project_id,
                    day_index=0,
                    reserved_microusd=0,
                    is_unpriced=is_unpriced,
                    bypassed=True,
                )
            raise SpendUnavailableError(str(exc)) from exc

        if not allowed:
            if reason == 1:
                raise UnpricedCallLimitExceededError(
                    cap_calls=effective_unpriced_cap,
                    used_calls=val,
                    retry_after_seconds=third,
                )
            raise SpendExceededError(
                cap_usd=cap_usd,
                spent_usd=microusd_to_usd(val),
                retry_after_seconds=third,
            )

        return SpendReservation(
            project_id=project_id,
            day_index=third,
            reserved_microusd=reserve_micro,
            is_unpriced=is_unpriced,
        )

    async def settle(
        self,
        reservation: SpendReservation,
        actual_usd: Optional[float],
        *,
        provider_called: bool = True,
        settings: Optional[Settings] = None,
    ) -> None:
        if reservation.settled or reservation.bypassed:
            return
        reservation.settled = True
        cfg = settings or get_settings()
        if actual_usd is None:
            actual_micro = reservation.reserved_microusd if provider_called else 0
        else:
            actual_micro = usd_to_microusd(actual_usd)
        needs_unpriced_release = reservation.is_unpriced and not provider_called
        if reservation.reserved_microusd == actual_micro and not needs_unpriced_release:
            return
        key = self._key(reservation.project_id, cfg)
        try:
            client = self._pool.get_client(cfg)
            script = client.register_script(SETTLE_SPEND_LUA)
            await script(
                keys=[key],
                args=[
                    str(reservation.day_index),
                    reservation.reserved_microusd,
                    actual_micro,
                    SPEND_TTL_SECONDS,
                    1 if reservation.is_unpriced else 0,
                    1 if provider_called else 0,
                ],
            )
        except (RedisError, OSError, TimeoutError) as exc:
            print(
                f"agentreplay-ingest: failed to settle daily spend for {reservation.project_id}: {exc}",
                file=sys.stderr,
            )

    async def get_daily_spend_usd(
        self,
        *,
        project_id: str,
        settings: Optional[Settings] = None,
    ) -> float:
        cfg = settings or get_settings()
        key = self._key(project_id, cfg)
        client = self._pool.get_client(cfg)
        script = client.register_script(GET_SPEND_LUA)
        micro = int(await script(keys=[key], args=[]))
        return microusd_to_usd(micro)

    async def get_daily_unpriced_calls(
        self,
        *,
        project_id: str,
        settings: Optional[Settings] = None,
    ) -> int:
        cfg = settings or get_settings()
        key = self._key(project_id, cfg)
        client = self._pool.get_client(cfg)
        script = client.register_script(GET_UNPRICED_LUA)
        return int(await script(keys=[key], args=[]))

    async def aclose(self) -> None:
        await self._pool.aclose()
