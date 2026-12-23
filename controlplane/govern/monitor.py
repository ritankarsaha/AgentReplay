"""Live monitor and kill switch.

On a guard denial (scope violation or spend-gate breach) the monitor:
  1. halts the guard, so every later tool call is denied and in-flight async
     tools are cancelled,
  2. delivers the alert through configured channels,
  3. records an `alert` span named `agentreplay.halt` and flushes it,
  4. runs `after_halt` callbacks once the incident is ingested.

The ingest API recognizes that span, marks the run `halted`, and opens an
incident row. Wire contract: ALERT_SPAN_TYPE / HALT_SPAN_NAME must match
`ingest/app/crud.py`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import smtplib
import ssl
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence, Tuple

import httpx

from agentreplay import _state
from agentreplay.collector import get_collector
from agentreplay.fingerprint import compute_fingerprint
from agentreplay.guard import GuardDecision
from agentreplay.span import Span

ALERT_SPAN_TYPE = "alert"
HALT_SPAN_NAME = "agentreplay.halt"
WEBHOOK_TIMEOUT_S = 3.0

AlertSink = Callable[[dict], None]

SEVERITY_ORDER = {
    "low": 0,
    "medium": 1,
    "high": 2,
    "critical": 3,
}


class AlertChannel(Protocol):
    name: str

    def deliver(self, alert: dict) -> dict:
        ...


class WebhookChannel:
    name = "webhook"

    def __init__(
        self,
        url: str,
        *,
        secret: Optional[str] = None,
        timeout_s: float = WEBHOOK_TIMEOUT_S,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        if not url:
            raise ValueError("webhook URL is required")

        self.url = url
        self.secret = secret
        self.timeout_s = timeout_s
        self._http = http_client

    def deliver(self, alert: dict) -> dict:
        body = json.dumps(alert, separators=(",", ":"), sort_keys=True).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "AgentReplay",
        }

        if self.secret:
            signature = hmac.new(
                self.secret.encode("utf-8"),
                body,
                hashlib.sha256,
            ).hexdigest()
            headers["X-AgentReplay-Signature"] = f"sha256={signature}"

        client = self._http or httpx.Client(timeout=self.timeout_s)
        try:
            response = client.post(self.url, content=body, headers=headers)
        finally:
            if self._http is None:
                client.close()

        return {
            "ok": response.status_code < 400,
            "status": response.status_code,
        }


class SlackChannel:
    name = "slack"

    def __init__(
        self,
        webhook_url: str,
        *,
        timeout_s: float = WEBHOOK_TIMEOUT_S,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        if not webhook_url:
            raise ValueError("Slack webhook URL is required")

        self.webhook_url = webhook_url
        self.timeout_s = timeout_s
        self._http = http_client

    def deliver(self, alert: dict) -> dict:
        payload = {
            "text": (
                f"*AgentReplay alert: {alert.get('severity', 'unknown')}*\n"
                f"Agent: `{alert.get('agent_id') or 'unknown'}`\n"
                f"Tool: `{alert.get('tool') or 'unknown'}`\n"
                f"Rule: `{alert.get('rule') or 'unknown'}`\n"
                f"Reason: {alert.get('reason') or 'No reason provided'}"
            )
        }

        client = self._http or httpx.Client(timeout=self.timeout_s)
        try:
            response = client.post(self.webhook_url, json=payload)
        finally:
            if self._http is None:
                client.close()

        return {
            "ok": response.status_code < 400,
            "status": response.status_code,
        }


class EmailChannel:
    name = "email"

    def __init__(
        self,
        *,
        smtp_host: str,
        smtp_port: int,
        sender: str,
        recipients: Sequence[str],
        username: Optional[str] = None,
        password: Optional[str] = None,
        use_tls: bool = True,
        timeout_s: float = 10.0,
        smtp_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        if not smtp_host:
            raise ValueError("SMTP host is required")
        if not 1 <= smtp_port <= 65535:
            raise ValueError("SMTP port must be between 1 and 65535")
        if not sender:
            raise ValueError("sender is required")
        if not recipients:
            raise ValueError("at least one recipient is required")
        if bool(username) != bool(password):
            raise ValueError("SMTP username and password must be provided together")

        self.smtp_host = smtp_host
        self.smtp_port = smtp_port
        self.sender = sender
        self.recipients = tuple(recipients)
        self.username = username
        self.password = password
        self.use_tls = use_tls
        self.timeout_s = timeout_s
        self.smtp_factory = smtp_factory

    def _message(self, alert: dict) -> EmailMessage:
        message = EmailMessage()
        message["From"] = self.sender
        message["To"] = ", ".join(self.recipients)
        message["Subject"] = (
            f"[AgentReplay {alert.get('severity', 'alert')}] "
            f"Agent halted: {alert.get('rule', 'unknown rule')}"
        )
        message.set_content(
            "\n".join(
                [
                    "AgentReplay alert",
                    "",
                    f"Agent: {alert.get('agent_id') or 'unknown'}",
                    f"Tool: {alert.get('tool') or 'unknown'}",
                    f"Rule: {alert.get('rule') or 'unknown'}",
                    f"Reason: {alert.get('reason') or 'No reason provided'}",
                    f"Halted at: {alert.get('halted_at') or 'unknown'}",
                ]
            )
        )
        return message

    def deliver(self, alert: dict) -> dict:
        factory = self.smtp_factory or smtplib.SMTP
        smtp = factory(self.smtp_host, self.smtp_port, timeout=self.timeout_s)

        try:
            if self.use_tls:
                smtp.starttls(context=ssl.create_default_context())
            if self.username:
                smtp.login(self.username, self.password)

            refused = smtp.send_message(
                self._message(alert),
                from_addr=self.sender,
                to_addrs=list(self.recipients),
            )
        finally:
            smtp.quit()

        if refused:
            return {
                "ok": False,
                "error": "RecipientsRefused",
                "refused": sorted(refused),
            }

        return {"ok": True}


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = 3
    initial_delay_s: float = 0.25
    max_delay_s: float = 2.0

    def __post_init__(self) -> None:
        if self.attempts < 1:
            raise ValueError("attempts must be at least 1")
        if self.initial_delay_s < 0:
            raise ValueError("initial_delay_s cannot be negative")
        if self.max_delay_s < self.initial_delay_s:
            raise ValueError("max_delay_s cannot be smaller than initial_delay_s")


@dataclass(frozen=True)
class AlertRoute:
    channels: Tuple[str, ...]
    agent_id: Optional[str] = None
    minimum_severity: str = "low"

    def __post_init__(self) -> None:
        if not self.channels:
            raise ValueError("a route must contain at least one channel")
        if self.minimum_severity not in SEVERITY_ORDER:
            raise ValueError(f"unknown severity: {self.minimum_severity}")


class CallbackChannel:
    def __init__(self, sink: AlertSink, index: int) -> None:
        self.name = f"sink_{index}"
        self.sink = sink

    def deliver(self, alert: dict) -> dict:
        self.sink(alert)
        return {"ok": True}


class Monitor:
    def __init__(
        self,
        *,
        webhook_url: Optional[str] = None,
        sinks: Optional[List[AlertSink]] = None,
        channels: Optional[List[AlertChannel]] = None,
        routes: Optional[List[AlertRoute]] = None,
        retry_policy: Optional[RetryPolicy] = None,
        sleeper: Callable[[float], None] = time.sleep,
        after_halt: Optional[List[AlertSink]] = None,
        severity: str = "high",
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        if severity not in SEVERITY_ORDER:
            raise ValueError(f"unknown severity: {severity}")

        self.channels: Dict[str, AlertChannel] = {}
        self.routes = list(routes or [])
        self.retry_policy = retry_policy or RetryPolicy()
        self.sleeper = sleeper
        self.after_halt = list(after_halt or [])
        self.severity = severity
        self._guard: Any = None
        self.alerts: List[dict] = []

        if webhook_url:
            self.channels["webhook"] = WebhookChannel(
                webhook_url,
                http_client=http_client,
            )

        for channel in channels or []:
            if channel.name in self.channels:
                raise ValueError(f"duplicate channel: {channel.name}")
            self.channels[channel.name] = channel

        for index, sink in enumerate(sinks or []):
            callback_channel = CallbackChannel(sink, index)
            self.channels[callback_channel.name] = callback_channel

        for route in self.routes:
            for channel_name in route.channels:
                if channel_name not in self.channels:
                    raise ValueError(f"unknown channel in route: {channel_name}")

    def attach(self, guard: Any) -> None:
        self._guard = guard

    def on_violation(
        self,
        tool_name: str,
        decision: GuardDecision,
        culprit_span_id: Optional[str],
    ) -> None:
        if self._guard is not None:
            self._guard.halt()

        agent_id = decision.details.get("agent_id")
        alert = {
            "kind": "scope_violation" if decision.rule not in ("spend_cap", "approval_required") else "spend_gate",
            "severity": self.severity,
            "agent_id": agent_id,
            "tool": tool_name,
            "rule": decision.rule,
            "reason": decision.reason,
            "culprit_span_id": culprit_span_id,
            "halted_at": datetime.now(timezone.utc).isoformat(),
        }
        delivery = self._deliver(alert)
        self.alerts.append({**alert, "delivery": delivery})
        self._record(alert, delivery)
        for callback in self.after_halt:
            try:
                callback(alert)
            except Exception:
                print("agentreplay: after_halt callback failed", file=sys.stderr)

    @staticmethod
    def _is_retryable(result: dict) -> bool:
        status = result.get("status")
        if status is None:
            return True
        return status == 429 or status >= 500

    def _deliver_with_retry(
        self,
        channel: AlertChannel,
        alert: dict,
    ) -> dict:
        delay = self.retry_policy.initial_delay_s
        last_result = {
            "ok": False,
            "error": "NoAttempts",
            "attempts": 0,
        }

        for attempt in range(1, self.retry_policy.attempts + 1):
            try:
                result = channel.deliver(alert)
            except Exception as exc:
                result = {
                    "ok": False,
                    "error": type(exc).__name__,
                }

            result = dict(result)
            result["attempts"] = attempt

            if result.get("ok"):
                return result

            last_result = result
            if not self._is_retryable(result):
                return result

            if attempt < self.retry_policy.attempts:
                self.sleeper(min(delay, self.retry_policy.max_delay_s))
                delay *= 2

        return last_result

    def _selected_channels(
        self,
        alert: dict,
    ) -> List[AlertChannel]:
        if not self.routes:
            return list(self.channels.values())

        selected: List[AlertChannel] = []
        alert_severity = SEVERITY_ORDER[alert["severity"]]

        for route in self.routes:
            if route.agent_id not in (None, alert["agent_id"]):
                continue
            if alert_severity < SEVERITY_ORDER[route.minimum_severity]:
                continue

            for channel_name in route.channels:
                channel = self.channels[channel_name]
                if channel not in selected:
                    selected.append(channel)

        return selected

    def _deliver(self, alert: dict) -> Dict[str, Any]:
        delivery: Dict[str, Any] = {}

        for channel in self._selected_channels(alert):
            delivery[channel.name] = self._deliver_with_retry(channel, alert)

        return delivery

    def _record(self, alert: dict, delivery: dict) -> None:
        if not (_state.is_initialized() and _state.get_config().enabled):
            return
        try:
            payload = dict(alert)
            span = Span(
                id=str(uuid.uuid4()),
                run_id=_state.get_run_id(),
                parent_id=None,
                type=ALERT_SPAN_TYPE,
                name=HALT_SPAN_NAME,
                input=payload,
                output={"delivery": delivery},
                error=None,
                started_at=datetime.now(timezone.utc),
                duration_ms=0.0,
                fingerprint=compute_fingerprint(
                    {
                        "halt": alert["culprit_span_id"],
                        "rule": alert["rule"],
                    }
                ),
            )
            get_collector().add(span)
            exporter = _state.get_exporter()
            if exporter is not None:
                exporter.flush()
        except Exception:
            print("agentreplay: failed to record halt alert", file=sys.stderr)
