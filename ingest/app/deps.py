from __future__ import annotations

import hmac
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from . import crud
from .config import Settings, get_settings
from .db import get_db
from .errors import DatabaseUnavailableError, get_request_id, is_auth_db_error
from .models import Project

logger = logging.getLogger("agentreplay.ingest")


def _bearer(authorization: Optional[str]) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "Missing or malformed Authorization header"
        )
    token = authorization[len("Bearer "):].strip()
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing API key")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in token):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Malformed API key")
    try:
        token.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Malformed API key") from exc
    return token


def require_bearer_token(authorization: Optional[str] = Header(default=None)) -> str:
    """Validate and extract the Bearer token before any DB session is touched."""
    return _bearer(authorization)


def _is_viewer_token(token: str, settings: Settings) -> bool:
    expected = settings.viewer_service_token
    return bool(expected) and hmac.compare_digest(token.encode(), expected.encode())


@dataclass
class ViewerUser:
    """A signed-in viewer user, vouched for by the viewer's server-side token."""

    email: str


async def get_viewer_user(
    token: str = Depends(require_bearer_token),
    x_viewer_email: Optional[str] = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> ViewerUser:
    """Account-level auth: only the Next.js viewer (holding the service token)
    may call these, on behalf of the Auth.js-verified `X-Viewer-Email`."""
    if not _is_viewer_token(token, settings):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid credentials")
    if not x_viewer_email:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Missing X-Viewer-Email")
    return ViewerUser(email=x_viewer_email.strip().lower())


async def require_viewer_service(
    token: str = Depends(require_bearer_token),
    settings: Settings = Depends(get_settings),
) -> None:
    if not _is_viewer_token(token, settings):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid credentials")


async def _run_auth_lookup(
    fn: Callable[..., Awaitable[Optional[Project]]], *args: Any, **kwargs: Any
) -> Optional[Project]:
    """Run an auth-path DB lookup and translate outages/schema drift into 503."""
    try:
        return await fn(*args, **kwargs)
    except Exception as exc:
        if is_auth_db_error(exc):
            rid = get_request_id()
            logger.exception(
                "Database failure during auth lookup (request_id=%s)",
                rid,
                extra={"request_id": rid},
            )
            raise DatabaseUnavailableError() from exc
        raise


async def get_current_project(
    token: str = Depends(require_bearer_token),
    x_viewer_email: Optional[str] = Header(default=None),
    x_project_id: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Project:
    """Resolve the calling project -- the multi-tenancy boundary (CLAUDE.md §7).

    Two ways in, both `Authorization: Bearer <token>`:
    - a project API key (SDK, CLI, CI gate): looked up by sha256 digest;
    - the viewer service token plus `X-Viewer-Email`/`X-Project-Id`: the
      project must be owned by that user. A non-owner gets the same 404 a
      missing project would, so project ids can't be probed.
    """
    if _is_viewer_token(token, settings):
        if not x_viewer_email or not x_project_id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "Missing X-Viewer-Email or X-Project-Id"
            )
        project = await _run_auth_lookup(
            crud.get_project_for_owner,
            db,
            project_id=x_project_id,
            owner_email=x_viewer_email.strip().lower(),
        )
        if project is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Project not found")
        return project

    project = await _run_auth_lookup(crud.get_project_by_api_key, db, token)
    if project is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid API key")
    return project
