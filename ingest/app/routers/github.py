from __future__ import annotations

from typing import Optional, Tuple

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from .. import crud
from ..config import Settings, get_settings
from ..db import get_db
from ..deps import (
    ProjectAuthContext,
    ViewerUser,
    get_current_project,
    get_current_project_context,
    get_viewer_user,
)
from ..github_app import (
    GitHubAPIError,
    GitHubAuthError,
    GitHubConfigError,
    GitHubNotFoundError,
    GitHubPermissionError,
    GitHubRateLimitError,
    GitHubValidationError,
    missing_required_permissions,
)
from ..github_pr import (
    GitHubNotConnectedError,
    GitHubRevokedError,
    complete_install_callback,
    create_install_url,
    get_config_for_project,
    get_installation_for_project,
    handle_github_webhook,
    list_audit_logs_for_project,
    refresh_installation_repositories,
    resolved_config_dict,
    revoke_github_access,
    save_project_github_config,
)
from ..models import GitHubInstallation, Project
from ..schemas import (
    GitHubAuditListOut,
    GitHubAuditLogOut,
    GitHubInstallCallbackRequest,
    GitHubInstallUrlOut,
    GitHubInstallationOut,
    GitHubProjectConfigIn,
    GitHubProjectConfigOut,
    GitHubRepoListOut,
    GitHubRepoOut,
    GitHubRevokeRequest,
    GitHubStatusOut,
)

router = APIRouter(tags=["github"])


def _installation_to_out(inst: GitHubInstallation) -> GitHubInstallationOut:
    missing = missing_required_permissions(inst.permissions)
    manage_url = (
        f"https://github.com/organizations/{inst.account_login}/settings/installations/{inst.installation_id}"
        if inst.account_type == "Organization" and inst.account_login
        else f"https://github.com/settings/installations/{inst.installation_id}"
    )
    return GitHubInstallationOut(
        installation_id=inst.installation_id,
        app_id=inst.app_id,
        account_login=inst.account_login,
        account_type=inst.account_type,
        repository_selection=inst.repository_selection,
        permissions=inst.permissions or {},
        has_required_permissions=len(missing) == 0,
        missing_permissions=missing,
        repositories=list(inst.repositories or []),
        status=inst.status,
        installed_by_email=inst.installed_by_email,
        installed_at=inst.installed_at,
        revoked_at=inst.revoked_at,
        revoked_by_email=inst.revoked_by_email,
        manage_url=manage_url,
    )


async def _owned_viewer_project(
    user: ViewerUser = Depends(get_viewer_user),
    x_project_id: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> Tuple[Project, ViewerUser]:
    if not x_project_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Missing X-Project-Id")
    project = await crud.get_project_for_owner(
        db, project_id=x_project_id, owner_email=user.email
    )
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Project not found")
    return project, user


def _map_github_error(exc: Exception) -> HTTPException:
    if isinstance(exc, GitHubValidationError):
        return HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
    if isinstance(exc, GitHubConfigError):
        return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc))
    if isinstance(exc, GitHubAuthError):
        return HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc))
    if isinstance(exc, (GitHubPermissionError, GitHubRevokedError)):
        return HTTPException(status.HTTP_403_FORBIDDEN, str(exc))
    if isinstance(exc, GitHubNotConnectedError):
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    if isinstance(exc, GitHubNotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, GitHubRateLimitError):
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        return HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, str(exc), headers=headers)
    if isinstance(exc, GitHubAPIError):
        return HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc))
    return HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc))


@router.get("/v1/github/status", response_model=GitHubStatusOut)
async def github_status(
    project: Project = Depends(get_current_project),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> GitHubStatusOut:
    inst = await get_installation_for_project(db, project.id)
    cfg = await get_config_for_project(db, project.id)
    return GitHubStatusOut(
        app_configured=settings.github_app_configured,
        app_slug=settings.github_app_slug,
        installation=_installation_to_out(inst) if inst is not None else None,
        config=GitHubProjectConfigOut(**resolved_config_dict(cfg)),
    )


@router.post("/v1/github/install-url", response_model=GitHubInstallUrlOut)
async def create_github_install_url(
    project_and_user: Tuple[Project, ViewerUser] = Depends(_owned_viewer_project),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> GitHubInstallUrlOut:
    project, user = project_and_user
    try:
        install_url = await create_install_url(
            db, project=project, owner_email=user.email, settings=settings
        )
    except Exception as exc:
        raise _map_github_error(exc)
    return GitHubInstallUrlOut(install_url=install_url)


@router.post("/v1/github/installations/callback", response_model=GitHubInstallationOut)
async def github_install_callback(
    body: GitHubInstallCallbackRequest,
    project_and_user: Tuple[Project, ViewerUser] = Depends(_owned_viewer_project),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> GitHubInstallationOut:
    project, user = project_and_user
    try:
        inst = await complete_install_callback(
            db,
            project=project,
            owner_email=user.email,
            installation_id=body.installation_id,
            setup_action=body.setup_action,
            state=body.state,
            code=body.code,
            settings=settings,
        )
    except Exception as exc:
        raise _map_github_error(exc)
    return _installation_to_out(inst)


@router.get("/v1/github/repositories", response_model=GitHubRepoListOut)
async def list_github_repositories(
    project: Project = Depends(get_current_project),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> GitHubRepoListOut:
    try:
        _, repos = await refresh_installation_repositories(
            db, project=project, settings=settings
        )
    except Exception as exc:
        raise _map_github_error(exc)
    return GitHubRepoListOut(
        repositories=[
            GitHubRepoOut(
                id=int(r["id"]),
                full_name=str(r["full_name"]),
                default_branch=str(r.get("default_branch") or "main"),
                private=bool(r.get("private", False)),
            )
            for r in repos
            if r.get("full_name") and r.get("id") is not None
        ]
    )


@router.put("/v1/github/config", response_model=GitHubProjectConfigOut)
async def update_github_config(
    body: GitHubProjectConfigIn,
    auth_ctx: ProjectAuthContext = Depends(get_current_project_context),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> GitHubProjectConfigOut:
    try:
        cfg = await save_project_github_config(
            db,
            project=auth_ctx.project,
            actor=auth_ctx.actor,
            settings=settings,
            repository_full_name=body.repository_full_name,
            base_branch=body.base_branch,
            test_dir=body.test_dir,
            fixture_dir=body.fixture_dir,
            spec_dir=body.spec_dir,
            test_filename_template=body.test_filename_template,
            fixture_filename_template=body.fixture_filename_template,
            spec_filename_template=body.spec_filename_template,
            branch_name_template=body.branch_name_template,
            pr_title_template=body.pr_title_template,
            commit_fixture=body.commit_fixture,
            commit_test=body.commit_test,
            commit_spec=body.commit_spec,
        )
    except Exception as exc:
        raise _map_github_error(exc)
    return GitHubProjectConfigOut(**resolved_config_dict(cfg))


@router.post("/v1/github/revoke", response_model=GitHubInstallationOut)
async def revoke_github(
    body: Optional[GitHubRevokeRequest] = None,
    auth_ctx: ProjectAuthContext = Depends(get_current_project_context),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> GitHubInstallationOut:
    try:
        inst = await revoke_github_access(
            db,
            project=auth_ctx.project,
            actor=auth_ctx.actor,
            settings=settings,
            uninstall_on_github=body.uninstall_on_github if body else False,
        )
    except Exception as exc:
        raise _map_github_error(exc)
    return _installation_to_out(inst)


@router.get("/v1/github/audit", response_model=GitHubAuditListOut)
async def list_github_audit(
    limit: int = Query(default=50, ge=1, le=200),
    project: Project = Depends(get_current_project),
    db: AsyncSession = Depends(get_db),
) -> GitHubAuditListOut:
    rows = await list_audit_logs_for_project(db, project.id, limit=limit)
    return GitHubAuditListOut(
        events=[
            GitHubAuditLogOut(
                id=r.id,
                actor=r.actor,
                action=r.action,
                installation_id=r.installation_id,
                repository_full_name=r.repository_full_name,
                details=r.details or {},
                created_at=r.created_at,
            )
            for r in rows
        ]
    )


@router.post("/v1/github/webhook")
async def github_webhook(
    request: Request,
    x_github_event: Optional[str] = Header(default=None),
    x_hub_signature_256: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict:
    raw_body = await request.body()
    try:
        return await handle_github_webhook(
            db,
            event=x_github_event or "",
            signature_header=x_hub_signature_256,
            raw_body=raw_body,
            settings=settings,
        )
    except GitHubAuthError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc))
