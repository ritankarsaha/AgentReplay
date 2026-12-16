from __future__ import annotations

import sys
from datetime import datetime
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from .. import crud
from ..billing import build_stripe_provider
from ..config import Settings, get_settings
from ..db import get_db
from ..deps import ViewerUser, authorize_project, get_viewer_user
from ..metering import (
    check_project_creation_quota,
    check_seat_addition_quota,
    get_billing_account,
    get_or_create_billing_account,
    sync_account_seat_count,
)
from ..models import ProjectMember

router = APIRouter(tags=["account"])


class ProjectOut(BaseModel):
    id: str
    name: str
    api_key_prefix: Optional[str]
    created_at: datetime
    role: str = "owner"


class ProjectListOut(BaseModel):
    projects: List[ProjectOut]


class CreateProjectRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class ProjectWithKeyOut(ProjectOut):
    # The only time the plaintext key is ever returned.
    api_key: str


class MemberRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+$")
    role: Literal["admin", "viewer"]


class MemberOut(BaseModel):
    email: str
    role: str


class MemberListOut(BaseModel):
    members: List[MemberOut]


def _out(p, role: str = "owner") -> ProjectOut:
    return ProjectOut(
        id=p.id, name=p.name, api_key_prefix=p.api_key_prefix, created_at=p.created_at, role=role
    )


@router.get("/v1/account/projects", response_model=ProjectListOut)
async def list_my_projects(
    user: ViewerUser = Depends(get_viewer_user), db: AsyncSession = Depends(get_db)
) -> ProjectListOut:
    projects = await crud.list_projects_for_user(db, email=user.email)
    return ProjectListOut(projects=[_out(p, role) for p, role in projects])


@router.post(
    "/v1/account/projects", response_model=ProjectWithKeyOut, status_code=status.HTTP_201_CREATED
)
async def create_my_project(
    body: CreateProjectRequest,
    user: ViewerUser = Depends(get_viewer_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> ProjectWithKeyOut:
    existing = await crud.list_projects_for_owner(db, owner_email=user.email)
    if settings.is_hosted:
        await check_project_creation_quota(
            db, owner_email=user.email, existing_count=len(existing), settings=settings
        )
    elif len(existing) >= settings.max_projects_per_user:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Project limit reached ({settings.max_projects_per_user}). Contact us for more.",
        )
    project, api_key = await crud.create_project(db, name=body.name.strip(), owner_email=user.email)
    if settings.is_hosted:
        await get_or_create_billing_account(db, user.email)
        await sync_account_seat_count(db, user.email)
    return ProjectWithKeyOut(**_out(project).model_dump(), api_key=api_key)


@router.post("/v1/account/projects/{project_id}/rotate-key", response_model=ProjectWithKeyOut)
async def rotate_my_project_key(
    project_id: str,
    user: ViewerUser = Depends(get_viewer_user),
    db: AsyncSession = Depends(get_db),
) -> ProjectWithKeyOut:
    """Issue a new key; the old one stops working immediately."""
    project, role = await authorize_project(db, project_id=project_id, email=user.email, write=True)
    api_key = await crud.rotate_project_key(db, project)
    return ProjectWithKeyOut(**_out(project, role).model_dump(), api_key=api_key)


def _check_can_manage(actor_role: str, *target_roles: Optional[str]) -> None:
    if actor_role != "owner" and "admin" in target_roles:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the owner can manage admins")


@router.get("/v1/account/projects/{project_id}/members", response_model=MemberListOut)
async def list_project_members(
    project_id: str,
    user: ViewerUser = Depends(get_viewer_user),
    db: AsyncSession = Depends(get_db),
) -> MemberListOut:
    await authorize_project(db, project_id=project_id, email=user.email, write=False)
    members = await crud.list_members(db, project_id)
    return MemberListOut(members=[MemberOut(email=m.email, role=m.role) for m in members])


async def _sync_seats_to_stripe(
    db: AsyncSession, owner_email: Optional[str], settings: Settings
) -> None:
    if not settings.is_hosted or not owner_email:
        return
    seats = await sync_account_seat_count(db, owner_email)
    if not settings.stripe_configured:
        return
    account = await get_billing_account(db, owner_email)
    if account is None or not account.stripe_subscription_item_seat_id:
        return
    try:
        provider = build_stripe_provider(settings)
        await provider.update_seat_quantity(
            subscription_item_id=account.stripe_subscription_item_seat_id,
            quantity=seats,
        )
    except Exception as exc:
        print(
            f"agentreplay-ingest: failed to sync seat quantity for {owner_email}: {exc}",
            file=sys.stderr,
        )


@router.put("/v1/account/projects/{project_id}/members", response_model=MemberOut)
async def set_project_member(
    project_id: str,
    body: MemberRequest,
    user: ViewerUser = Depends(get_viewer_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> MemberOut:
    """Add a member, or change an existing member's role."""
    project, role = await authorize_project(db, project_id=project_id, email=user.email, write=True)
    email = body.email.strip().lower()
    if email == project.owner_email:
        raise HTTPException(status.HTTP_409_CONFLICT, "The owner's role cannot be changed")
    member = await db.get(ProjectMember, (project_id, email))
    _check_can_manage(role, body.role, member.role if member else None)
    if member is None:
        await check_seat_addition_quota(
            db,
            owner_email=project.owner_email,
            candidate_email=email,
            settings=settings,
        )
        db.add(ProjectMember(project_id=project_id, email=email, role=body.role))
    else:
        member.role = body.role
    await db.flush()
    await _sync_seats_to_stripe(db, project.owner_email, settings)
    return MemberOut(email=email, role=body.role)


@router.delete(
    "/v1/account/projects/{project_id}/members/{email}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_project_member(
    project_id: str,
    email: str,
    user: ViewerUser = Depends(get_viewer_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> None:
    project, role = await authorize_project(db, project_id=project_id, email=user.email, write=True)
    member = await db.get(ProjectMember, (project_id, email.strip().lower()))
    if member is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Member not found")
    _check_can_manage(role, member.role)
    await db.delete(member)
    await db.flush()
    await _sync_seats_to_stripe(db, project.owner_email, settings)
