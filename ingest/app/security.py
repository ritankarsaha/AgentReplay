"""API-key generation/hashing and a small in-process rate limiter.

Keys are shown to the user exactly once (at creation/rotation) and only a
sha256 digest is stored. API keys are high-entropy random tokens, not
user-chosen passwords, so a fast unsalted hash is the right tool here (same
approach as GitHub/Stripe token storage) -- a slow KDF would only add
latency to every ingest request.
"""
from __future__ import annotations

import hashlib
import ipaddress
import secrets
from typing import Iterable, Optional, Sequence, Tuple, Union

from fastapi import Request

from .rate_limit import RedisRateLimiter
from .spend import DailySpendGuard

KEY_PREFIX_LEN = 11  # "ar_" + 8 chars: enough to recognise a key in a UI, useless to attackers


def hash_api_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def generate_api_key() -> Tuple[str, str, str]:
    """Return `(plaintext_key, sha256_hex, display_prefix)`."""
    key = f"ar_{secrets.token_urlsafe(32)}"
    return key, hash_api_key(key), key[:KEY_PREFIX_LEN]


def generate_project_id() -> str:
    return f"proj_{secrets.token_hex(6)}"


IPNetwork = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]
IPAddr = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]


def _normalize_ip(raw: str) -> Optional[IPAddr]:
    text = raw.strip()
    if not text:
        return None
    if text.startswith("[") and "]" in text:
        text = text[1 : text.index("]")]
    elif text.count(":") == 1 and "." in text:
        text = text.split(":", 1)[0]
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _parse_trusted_proxies(trusted_proxies: Union[str, Sequence[str], Iterable[str]]) -> list[IPNetwork]:
    if isinstance(trusted_proxies, str):
        items = [part.strip() for part in trusted_proxies.split(",") if part.strip()]
    else:
        items = [str(part).strip() for part in trusted_proxies if str(part).strip()]
    networks: list[IPNetwork] = []
    for item in items:
        try:
            net = ipaddress.ip_network(item, strict=False)
        except ValueError:
            continue
        if isinstance(net, ipaddress.IPv6Network) and net.network_address.ipv4_mapped is not None:
            if net.prefixlen >= 96:
                net = ipaddress.ip_network(
                    (net.network_address.ipv4_mapped, net.prefixlen - 96), strict=False
                )
            else:
                continue
        networks.append(net)
    return networks


def _is_trusted(addr: IPAddr, networks: Sequence[IPNetwork]) -> bool:
    return any(addr in net for net in networks)


def extract_client_ip(
    request: Optional[Request],
    trusted_proxies: Union[str, Sequence[str], Iterable[str]] = "",
) -> str:
    if request is None or request.client is None or not request.client.host:
        return "unknown"
    raw_peer = request.client.host
    peer_addr = _normalize_ip(raw_peer)
    if peer_addr is None:
        return raw_peer.strip() or "unknown"

    networks = _parse_trusted_proxies(trusted_proxies)
    if not networks or not _is_trusted(peer_addr, networks):
        return str(peer_addr)

    xff_values = request.headers.getlist("x-forwarded-for") if hasattr(request.headers, "getlist") else []
    if not xff_values:
        single_xff = request.headers.get("x-forwarded-for")
        if single_xff:
            xff_values = [single_xff]

    if xff_values:
        hops: list[str] = []
        for header_val in xff_values:
            hops.extend(part.strip() for part in header_val.split(",") if part.strip())
        for raw_hop in reversed(hops):
            hop_addr = _normalize_ip(raw_hop)
            if hop_addr is None:
                return str(peer_addr)
            if not _is_trusted(hop_addr, networks):
                return str(hop_addr)
        first_hop = _normalize_ip(hops[0]) if hops else None
        return str(first_hop or peer_addr)

    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        real_addr = _normalize_ip(real_ip)
        if real_addr is not None:
            return str(real_addr)

    return str(peer_addr)


RateLimiter = RedisRateLimiter
rate_limiter = RedisRateLimiter()
spend_guard = DailySpendGuard()
