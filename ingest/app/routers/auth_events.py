from __future__ import annotations

from typing import Optional, Union

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from .. import crud
from ..db import get_db
from ..deps import require_viewer_service
from ..pagination import mark_deprecated_list, parse_ts_cursor_or_400
from ..schemas import (
    LoginEventIn,
    LoginEventListOut,
    LoginEventOut,
    PaginatedOut,
    login_event_to_out,
)

router = APIRouter(tags=["auth-events"])

# Sign-ins are an operator-wide audit log, not tenant data -- stored under a
# fixed scope and readable only with the viewer service token.
VIEWER_AUDIT_SCOPE = "viewer"


@router.post("/v1/auth-events", response_model=LoginEventOut, status_code=status.HTTP_201_CREATED)
async def create_login_event(
    body: LoginEventIn,
    _: None = Depends(require_viewer_service),
    db: AsyncSession = Depends(get_db),
) -> LoginEventOut:
    """Records one viewer Google sign-in (`web/auth.ts`'s `events.signIn`).

    Best-effort from the caller's side by convention (the viewer must never
    let a logging failure block a real sign-in) -- this endpoint itself is
    a normal write, no special handling needed here.
    """
    event = await crud.insert_login_event(
        db,
        project_id=VIEWER_AUDIT_SCOPE,
        email=body.email,
        name=body.name,
        image=body.image,
        provider=body.provider,
    )
    return login_event_to_out(event)


@router.get("/v1/auth-events", response_model=Union[PaginatedOut[LoginEventOut], LoginEventListOut])
async def list_login_events(
    response: Response,
    _: None = Depends(require_viewer_service),
    db: AsyncSession = Depends(get_db),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: Optional[str] = Query(default=None),
    envelope: bool = Query(default=False),
    include_total: bool = Query(default=False),
) -> Union[PaginatedOut[LoginEventOut], LoginEventListOut]:
    """Backs the viewer's `/logins` table -- who has signed in, most recent first."""
    cursor_key = parse_ts_cursor_or_400(cursor, "auth_events")
    use_envelope = cursor is not None or envelope
    events, next_cursor, total_count = await crud.list_login_events_page(
        db,
        limit=limit,
        cursor_key=cursor_key,
        include_total=include_total and use_envelope,
    )
    items = [login_event_to_out(e) for e in events]
    if use_envelope:
        return PaginatedOut[LoginEventOut](
            items=items, next_cursor=next_cursor, total_count=total_count
        )
    mark_deprecated_list(response, "/v1/auth-events")
    return LoginEventListOut(events=items)
