"""Run a module as __main__ with every outbound network path blocked, and report attempts.

    python tests/_netguard.py examples.gallery.anthropic_raw

Blocking the socket calls (instead of only watching stdout) catches attempts that library code
swallows: a telemetry thread, an exporter flush, a model-price download. Each attempt is counted
and a final `NETWORK_ATTEMPTS=<n> [...]` line goes to stderr; the exit status is the module's own.
"""

from __future__ import annotations

import atexit
import runpy
import socket
import sys

attempts: list = []


def _deny(kind: str):
    def blocked(*args, **kwargs):
        attempts.append((kind, str(args[1:2] or args[:1])[:90]))
        raise OSError(f"network blocked by tests/_netguard.py ({kind})")

    return blocked


socket.socket.connect = _deny("connect")  # type: ignore[method-assign]
socket.socket.connect_ex = _deny("connect_ex")  # type: ignore[method-assign]
socket.socket.sendto = _deny("sendto")  # type: ignore[method-assign]
socket.create_connection = _deny("create_connection")  # type: ignore[assignment]
socket.getaddrinfo = _deny("getaddrinfo")  # type: ignore[assignment]


@atexit.register
def _report() -> None:
    print(f"NETWORK_ATTEMPTS={len(attempts)} {attempts[:5]}", file=sys.stderr)


if __name__ == "__main__":
    runpy.run_module(sys.argv[1], run_name="__main__", alter_sys=True)
