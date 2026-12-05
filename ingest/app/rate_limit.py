from __future__ import annotations

import math
import sys
import uuid
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from fastapi import HTTPException, status
from redis.exceptions import RedisError

from .config import Settings, get_settings
from .quotas import PlanQuota
from .redis_client import RedisClientPool

SLIDING_WINDOW_MULTI_LUA = """
local n = #KEYS
local member_id = ARGV[1]
local t = redis.call("TIME")
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

local denied_idx = 0
local max_retry_ms = 0

for i = 1, n do
    local key = KEYS[i]
    local window_ms = tonumber(ARGV[1 + (i - 1) * 2 + 1])
    local limit = tonumber(ARGV[1 + (i - 1) * 2 + 2])
    if limit <= 0 then
        if denied_idx == 0 then
            denied_idx = i
        end
        if window_ms > max_retry_ms then
            max_retry_ms = window_ms
        end
    else
        local window_start = now_ms - window_ms
        redis.call("ZREMRANGEBYSCORE", key, "-inf", window_start)
        local count = redis.call("ZCARD", key)
        if count >= limit then
            local oldest = redis.call("ZRANGE", key, 0, 0, "WITHSCORES")
            local retry_ms = window_ms
            if oldest and #oldest >= 2 then
                local oldest_score = tonumber(oldest[2])
                retry_ms = math.max(1, (oldest_score + window_ms) - now_ms)
            end
            redis.call("PEXPIRE", key, window_ms)
            if denied_idx == 0 then
                denied_idx = i
            end
            if retry_ms > max_retry_ms then
                max_retry_ms = retry_ms
            end
        end
    end
end

if denied_idx > 0 then
    return {0, denied_idx, max_retry_ms}
end

for i = 1, n do
    local key = KEYS[i]
    local window_ms = tonumber(ARGV[1 + (i - 1) * 2 + 1])
    local member = tostring(now_ms) .. ":" .. member_id .. ":" .. tostring(i)
    redis.call("ZADD", key, now_ms, member)
    redis.call("PEXPIRE", key, window_ms)
end

return {1, 0, 0}
"""


@dataclass(frozen=True)
class RateLimitRule:
    key: str
    limit: int
    window_seconds: float
    label: str = "requests"


class RedisRateLimiter:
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

    def _prefixed_key(self, key: str, settings: Settings) -> str:
        prefix = settings.rate_limit_redis_prefix.strip(":")
        return f"{prefix}:{key}" if prefix else key

    async def _run_rules(
        self, client: Any, rules: Sequence[RateLimitRule], settings: Settings
    ) -> tuple[int, int, int]:
        keys = [self._prefixed_key(r.key, settings) for r in rules]
        args: list[Any] = [uuid.uuid4().hex]
        for rule in rules:
            window_ms = max(1, int(round(rule.window_seconds * 1000)))
            args.append(window_ms)
            args.append(int(rule.limit))
        script = client.register_script(SLIDING_WINDOW_MULTI_LUA)
        result = await script(keys=keys, args=args)
        return int(result[0]), int(result[1]), int(result[2])

    def _handle_redis_failure(self, exc: Exception, settings: Settings) -> None:
        print(
            f"agentreplay-ingest: redis rate limiter error ({settings.rate_limit_failure_policy}): {exc}",
            file=sys.stderr,
        )
        if settings.rate_limit_failure_policy == "fail_open":
            return
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Rate limiting service unavailable",
            headers={"Retry-After": "5"},
        )

    async def check_many(
        self,
        rules: Sequence[RateLimitRule],
        *,
        settings: Optional[Settings] = None,
    ) -> None:
        if not rules:
            return
        cfg = settings or get_settings()
        try:
            client = self._pool.get_client(cfg)
            allowed, denied_idx, retry_ms = await self._run_rules(client, rules, cfg)
        except HTTPException:
            raise
        except (RedisError, OSError, TimeoutError) as exc:
            self._handle_redis_failure(exc, cfg)
            return

        if not allowed:
            idx = max(0, min(len(rules) - 1, denied_idx - 1))
            limiting = rules[idx]
            retry_after = max(1, math.ceil(retry_ms / 1000))
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                f"Rate limit exceeded ({limiting.limit} {limiting.label} per {int(limiting.window_seconds)}s)",
                headers={"Retry-After": str(retry_after)},
            )

    async def check(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: float,
        label: str = "requests",
        settings: Optional[Settings] = None,
    ) -> None:
        await self.check_many(
            [RateLimitRule(key=key, limit=limit, window_seconds=window_seconds, label=label)],
            settings=settings,
        )

    async def check_ingest(
        self,
        *,
        project_id: str,
        client_ip: str,
        quota: PlanQuota,
        settings: Optional[Settings] = None,
    ) -> None:
        await self.check_many(
            [
                RateLimitRule(
                    key=f"ingest:ip:{client_ip}",
                    limit=quota.ingest_ip_rate_limit_per_min,
                    window_seconds=60,
                    label="requests",
                ),
                RateLimitRule(
                    key=f"ingest:proj:{project_id}",
                    limit=quota.ingest_rate_limit_per_min,
                    window_seconds=60,
                    label="requests",
                ),
            ],
            settings=settings,
        )

    async def check_api(
        self,
        *,
        project_id: str,
        client_ip: str,
        quota: PlanQuota,
        settings: Optional[Settings] = None,
    ) -> None:
        await self.check_many(
            [
                RateLimitRule(
                    key=f"api:ip:{client_ip}",
                    limit=quota.api_ip_rate_limit_per_min,
                    window_seconds=60,
                    label="API requests",
                ),
                RateLimitRule(
                    key=f"api:proj:{project_id}",
                    limit=quota.api_rate_limit_per_min,
                    window_seconds=60,
                    label="API requests",
                ),
            ],
            settings=settings,
        )

    async def check_llm(
        self,
        *,
        project_id: str,
        client_ip: str,
        quota: PlanQuota,
        settings: Optional[Settings] = None,
    ) -> None:
        await self.check_many(
            [
                RateLimitRule(
                    key=f"llm:ip:{client_ip}",
                    limit=quota.llm_ip_rate_limit_per_hour,
                    window_seconds=3600,
                    label="LLM-backed requests",
                ),
                RateLimitRule(
                    key=f"llm:proj:{project_id}",
                    limit=quota.llm_rate_limit_per_hour,
                    window_seconds=3600,
                    label="LLM-backed requests",
                ),
            ],
            settings=settings,
        )

    async def check_auth_failure(
        self,
        *,
        client_ip: str,
        settings: Optional[Settings] = None,
    ) -> None:
        cfg = settings or get_settings()
        await self.check(
            f"auth_fail:ip:{client_ip}",
            limit=cfg.auth_fail_ip_rate_limit_per_min,
            window_seconds=60,
            label="failed authentication attempts",
            settings=cfg,
        )

    async def reset(self, settings: Optional[Settings] = None) -> None:
        cfg = settings or get_settings()
        client = self._pool.get_client(cfg)
        prefix = cfg.rate_limit_redis_prefix.strip(":")
        pattern = f"{prefix}:*" if prefix else "*"
        cursor = 0
        while True:
            cursor, keys = await client.scan(cursor=cursor, match=pattern, count=500)
            if keys:
                await client.delete(*keys)
            if cursor == 0:
                break

    async def aclose(self) -> None:
        await self._pool.aclose()
