from __future__ import annotations

import asyncio
import hmac
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Optional

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from . import crud
from .assertion_spec import AssertionSpecNotConfigured, RunNotClassifiedError
from .classifier import ClassifierNotConfigured
from .config import Settings, get_settings
from .db import get_db
from .models import Project
from .pricing import is_model_priced, parse_extra_prices, reservation_amount_usd, usage_cost_usd
from .quotas import quota_for_project
from .rate_limit import RedisRateLimiter
from .security import extract_client_ip, rate_limiter, spend_guard
from .spend import (
    DailySpendGuard,
    SpendExceededError,
    SpendReservation,
    SpendUnavailableError,
    UnpricedCallLimitExceededError,
    UnpricedModelError,
    spend_error_to_http,
)
from .testgen import EntrypointFormatError


def _bearer(authorization: Optional[str]) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "Missing or malformed Authorization header"
        )
    token = authorization[len("Bearer "):].strip()
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing API key")
    return token


def _is_viewer_token(token: str, settings: Settings) -> bool:
    expected = settings.viewer_service_token
    return bool(expected) and hmac.compare_digest(token.encode(), expected.encode())


@dataclass
class ViewerUser:
    """A signed-in viewer user, vouched for by the viewer's server-side token."""

    email: str


async def get_viewer_user(
    authorization: Optional[str] = Header(default=None),
    x_viewer_email: Optional[str] = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> ViewerUser:
    """Account-level auth: only the Next.js viewer (holding the service token)
    may call these, on behalf of the Auth.js-verified `X-Viewer-Email`."""
    if not _is_viewer_token(_bearer(authorization), settings):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid credentials")
    if not x_viewer_email:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Missing X-Viewer-Email")
    return ViewerUser(email=x_viewer_email.strip().lower())


async def require_viewer_service(
    authorization: Optional[str] = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    if not _is_viewer_token(_bearer(authorization), settings):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid credentials")


def get_rate_limiter(request: Request) -> RedisRateLimiter:
    return getattr(request.app.state, "rate_limiter", rate_limiter)


def get_spend_guard(request: Request) -> DailySpendGuard:
    return getattr(request.app.state, "spend_guard", spend_guard)


class LLMBudgetContext:
    def __init__(
        self,
        *,
        spend_guard: DailySpendGuard,
        reservation: SpendReservation,
        model: str,
        settings: Settings,
    ) -> None:
        self._spend_guard = spend_guard
        self._reservation = reservation
        self._model = model
        self._settings = settings
        self._usage: Any = None
        self._provider_called: bool = False

    def record_usage(self, usage: Any, *, model: Optional[str] = None) -> None:
        self._provider_called = True
        if usage is not None:
            self._usage = usage
        if model:
            self._model = model

    def mark_provider_called(self, called: bool = True) -> None:
        self._provider_called = called

    async def settle(self) -> None:
        extra_prices = parse_extra_prices(self._settings.model_prices_json)
        actual_usd = usage_cost_usd(self._usage, self._model, extra_prices=extra_prices)
        await self._spend_guard.settle(
            self._reservation,
            actual_usd,
            provider_called=self._provider_called,
            settings=self._settings,
        )


async def check_api_rate_limit(
    *,
    request: Request,
    project: Project,
    limiter: RedisRateLimiter,
    settings: Settings,
) -> None:
    quota = quota_for_project(project, settings)
    client_ip = extract_client_ip(request, settings.trusted_proxy_list)
    await limiter.check_api(
        project_id=project.id,
        client_ip=client_ip,
        quota=quota,
        settings=settings,
    )


@asynccontextmanager
async def llm_budget_guard(
    *,
    request: Request,
    project: Project,
    limiter: RedisRateLimiter,
    spend_guard: DailySpendGuard,
    settings: Settings,
    model: str,
    prompt_chars: int = 0,
    max_output_tokens: Optional[int] = None,
) -> AsyncIterator[LLMBudgetContext]:
    quota = quota_for_project(project, settings)
    client_ip = extract_client_ip(request, settings.trusted_proxy_list)
    await limiter.check_llm(
        project_id=project.id,
        client_ip=client_ip,
        quota=quota,
        settings=settings,
    )
    extra_prices = parse_extra_prices(settings.model_prices_json)
    is_unpriced = not is_model_priced(model, extra_prices=extra_prices)
    reserve_tokens = (
        max_output_tokens
        if max_output_tokens is not None
        else settings.llm_spend_reserve_output_tokens
    )
    reserve_usd = reservation_amount_usd(
        prompt_chars,
        model,
        reserve_output_tokens=reserve_tokens,
        fallback_reserve_usd=settings.llm_spend_reserve_usd,
        extra_prices=extra_prices,
    )
    try:
        reservation = await spend_guard.reserve(
            project_id=project.id,
            cap_usd=quota.llm_daily_spend_cap_usd,
            reserve_usd=reserve_usd,
            is_unpriced=is_unpriced,
            unpriced_call_cap=quota.llm_daily_unpriced_call_cap,
            model=model,
            settings=settings,
        )
    except (
        SpendExceededError,
        SpendUnavailableError,
        UnpricedCallLimitExceededError,
        UnpricedModelError,
    ) as exc:
        raise spend_error_to_http(exc) from exc

    ctx = LLMBudgetContext(
        spend_guard=spend_guard,
        reservation=reservation,
        model=model,
        settings=settings,
    )
    try:
        yield ctx
        ctx.mark_provider_called(True)
    except (
        RunNotClassifiedError,
        AssertionSpecNotConfigured,
        ClassifierNotConfigured,
        EntrypointFormatError,
    ):
        ctx.mark_provider_called(False)
        raise
    except BaseException as exc:
        ctx.mark_provider_called(True)
        exc_usage = getattr(exc, "usage", None)
        if exc_usage is not None:
            ctx.record_usage(exc_usage)
        raise
    finally:
        await asyncio.shield(ctx.settle())


async def get_current_project(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_viewer_email: Optional[str] = Header(default=None),
    x_project_id: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    limiter: RedisRateLimiter = Depends(get_rate_limiter),
) -> Project:
    """Resolve the calling project -- the multi-tenancy boundary (CLAUDE.md §7).

    Two ways in, both `Authorization: Bearer <token>`:
    - a project API key (SDK, CLI, CI gate): looked up by sha256 digest;
    - the viewer service token plus `X-Viewer-Email`/`X-Project-Id`: the
      project must be owned by that user. A non-owner gets the same 404 a
      missing project would, so project ids can't be probed.
    """
    token = _bearer(authorization)

    if _is_viewer_token(token, settings):
        if not x_viewer_email or not x_project_id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "Missing X-Viewer-Email or X-Project-Id"
            )
        project = await crud.get_project_for_owner(
            db, project_id=x_project_id, owner_email=x_viewer_email.strip().lower()
        )
        if project is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Project not found")
        return project

    project = await crud.get_project_by_api_key(db, token)
    if project is None:
        client_ip = extract_client_ip(request, settings.trusted_proxy_list)
        await limiter.check_auth_failure(client_ip=client_ip, settings=settings)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid API key")
    return project
