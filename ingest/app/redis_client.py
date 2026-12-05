from __future__ import annotations

import asyncio
from typing import Any, Optional
from urllib.parse import unquote, urlparse
from weakref import WeakKeyDictionary

import redis.asyncio as aioredis
from redis.asyncio.sentinel import Sentinel

from .config import Settings, get_settings

SENTINEL_SCHEMES = ("sentinel", "redis+sentinel", "rediss+sentinel")


def _build_redis_client(url: str, timeout: float) -> Any:
    parsed = urlparse(url)
    if parsed.scheme in SENTINEL_SCHEMES:
        netloc = parsed.netloc
        auth_part = ""
        hosts_part = netloc
        if "@" in netloc:
            auth_part, hosts_part = netloc.rsplit("@", 1)
        username: Optional[str] = None
        password: Optional[str] = None
        if auth_part:
            if ":" in auth_part:
                raw_user, raw_pass = auth_part.split(":", 1)
                username = unquote(raw_user) or None
                password = unquote(raw_pass) or None
            else:
                password = unquote(auth_part) or None

        sentinels: list[tuple[str, int]] = []
        for entry in hosts_part.split(","):
            host_port = entry.strip()
            if not host_port:
                continue
            if host_port.startswith("[") and "]" in host_port:
                end = host_port.index("]")
                host = host_port[1:end]
                rest = host_port[end + 1 :]
                port = int(rest[1:]) if rest.startswith(":") and rest[1:] else 26379
            elif ":" in host_port:
                host, raw_port = host_port.rsplit(":", 1)
                port = int(raw_port)
            else:
                host, port = host_port, 26379
            sentinels.append((host, port))

        if not sentinels:
            raise ValueError("Sentinel URL must specify at least one sentinel host")

        path_parts = [p for p in parsed.path.split("/") if p]
        service_name = path_parts[0] if path_parts else "mymaster"
        db = int(path_parts[1]) if len(path_parts) > 1 else 0
        conn_kwargs: dict[str, Any] = {
            "socket_connect_timeout": timeout,
            "socket_timeout": timeout,
            "decode_responses": False,
            "db": db,
        }
        if username is not None:
            conn_kwargs["username"] = username
        if password is not None:
            conn_kwargs["password"] = password
        if parsed.scheme == "rediss+sentinel":
            conn_kwargs["ssl"] = True
        sentinel_kwargs = {k: v for k, v in conn_kwargs.items() if k != "db"}
        sentinel = Sentinel(sentinels, sentinel_kwargs=sentinel_kwargs, **conn_kwargs)
        return sentinel.master_for(service_name, **conn_kwargs)

    return aioredis.Redis.from_url(
        url,
        decode_responses=False,
        socket_connect_timeout=timeout,
        socket_timeout=timeout,
    )


class RedisClientPool:
    def __init__(
        self,
        *,
        redis_url: Optional[str] = None,
        redis_client: Optional[Any] = None,
        socket_timeout: Optional[float] = None,
    ) -> None:
        self._redis_url = redis_url
        self._explicit_client = redis_client
        self._socket_timeout = socket_timeout
        self._clients: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, float], Any]] = (
            WeakKeyDictionary()
        )

    def get_client(self, settings: Optional[Settings] = None) -> Any:
        if self._explicit_client is not None:
            return self._explicit_client
        cfg = settings or get_settings()
        url = self._redis_url or cfg.redis_url
        timeout = (
            self._socket_timeout
            if self._socket_timeout is not None
            else cfg.rate_limit_redis_timeout_s
        )
        loop = asyncio.get_running_loop()
        per_loop = self._clients.setdefault(loop, {})
        key = (url, float(timeout))
        client = per_loop.get(key)
        if client is None:
            client = _build_redis_client(url, float(timeout))
            per_loop[key] = client
        return client

    async def aclose(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        per_loop = self._clients.pop(loop, None)
        if not per_loop:
            return
        for client in per_loop.values():
            close_fn = getattr(client, "aclose", None) or getattr(client, "close", None)
            if close_fn is not None:
                res = close_fn()
                if asyncio.iscoroutine(res):
                    await res
