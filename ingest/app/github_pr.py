from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agentreplay.testgen.test_template import slugify_run_id

from . import crud
from .assertion_spec import AssertionSpec, RunNotClassifiedError, generate_assertion_spec
from .config import Settings
from .github_app import (
    GitHubAppClient,
    GitHubAuthError,
    GitHubConfigError,
    GitHubConflictError,
    GitHubPermissionError,
    GitHubValidationError,
    _state_secret,
    build_template_context,
    join_repo_path,
    missing_required_permissions,
    normalize_relative_dir,
    redact_secrets,
    render_template,
    sign_install_state,
    split_repo_full_name,
    validate_branch_name,
    validate_branch_template,
    validate_filename_template,
    validate_pr_title_template,
    validate_repo_full_name,
    verify_install_state,
    verify_webhook_signature,
)
from .models import (
    GeneratedTestPR,
    GitHubAuditLog,
    GitHubInstallState,
    GitHubInstallation,
    GitHubProjectConfig,
    Project,
    Run,
)
from .testgen import generate_test_files_for_run, validate_entrypoint_shape

DEFAULT_TEST_DIR = "tests/agentreplay"
DEFAULT_FIXTURE_DIR = "tests/agentreplay"
DEFAULT_SPEC_DIR = "tests/agentreplay/specs"
DEFAULT_TEST_FILENAME_TEMPLATE = "test_{slug}.py"
DEFAULT_FIXTURE_FILENAME_TEMPLATE = "fixture_{slug}.py"
DEFAULT_SPEC_FILENAME_TEMPLATE = "{slug}.json"
DEFAULT_BRANCH_NAME_TEMPLATE = "agentreplay/regression-{slug}"
DEFAULT_PR_TITLE_TEMPLATE = "[AgentReplay] Add regression test for {failure_class} ({run_id})"

_RUN_PR_LOCKS: Dict[Tuple[str, str, str], asyncio.Lock] = {}


class GitHubNotConnectedError(Exception):
    pass


class GitHubRevokedError(Exception):
    pass


class RunNotFailedError(Exception):
    pass


@dataclass
class OpenPRResult:
    pr_record: GeneratedTestPR
    action: str
    files_committed: List[str]
    fixture_filename: str
    fixture_source: str
    test_filename: str
    test_source: str
    spec_filename: str
    spec_source: str
    assertion_spec: Optional[dict]
    pr_title: str
    pr_body: str


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _pr_lock(project_id: str, run_id: str, repo_full_name: str) -> asyncio.Lock:
    key = (project_id, run_id, repo_full_name.lower())
    lock = _RUN_PR_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _RUN_PR_LOCKS[key] = lock
    return lock


def _git_blob_sha1(content: str) -> str:
    raw = content.encode("utf-8")
    header = f"blob {len(raw)}\0".encode("ascii")
    return hashlib.sha1(header + raw).hexdigest()


def _sha256_json(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _pr_marker(run_id: str, project_id: str) -> str:
    return f"<!-- agentreplay:run-id:{run_id}:project-id:{project_id} -->"


async def record_audit(
    session: AsyncSession,
    *,
    project_id: str,
    actor: str,
    action: str,
    installation_id: Optional[int] = None,
    repository_full_name: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
) -> GitHubAuditLog:
    row = GitHubAuditLog(
        id=str(uuid.uuid4()),
        project_id=project_id,
        actor=actor,
        action=action,
        installation_id=installation_id,
        repository_full_name=repository_full_name,
        details=details or {},
        created_at=datetime.now(timezone.utc),
    )
    session.add(row)
    await session.flush()
    return row


async def get_installation_for_project(
    session: AsyncSession, project_id: str
) -> Optional[GitHubInstallation]:
    return await session.scalar(
        select(GitHubInstallation).where(GitHubInstallation.project_id == project_id)
    )


async def get_config_for_project(
    session: AsyncSession, project_id: str
) -> Optional[GitHubProjectConfig]:
    return await session.scalar(
        select(GitHubProjectConfig).where(GitHubProjectConfig.project_id == project_id)
    )


async def list_audit_logs_for_project(
    session: AsyncSession, project_id: str, *, limit: int = 50
) -> List[GitHubAuditLog]:
    result = await session.scalars(
        select(GitHubAuditLog)
        .where(GitHubAuditLog.project_id == project_id)
        .order_by(GitHubAuditLog.created_at.desc())
        .limit(limit)
    )
    return list(result)


async def get_pr_for_run(
    session: AsyncSession, *, project_id: str, run_id: str
) -> Optional[GeneratedTestPR]:
    return await session.scalar(
        select(GeneratedTestPR)
        .where(
            GeneratedTestPR.project_id == project_id,
            GeneratedTestPR.run_id == run_id,
        )
        .order_by(GeneratedTestPR.updated_at.desc())
    )


def resolved_config_dict(config: Optional[GitHubProjectConfig]) -> Dict[str, Any]:
    if config is None:
        return {
            "repository_full_name": None,
            "base_branch": None,
            "test_dir": DEFAULT_TEST_DIR,
            "fixture_dir": DEFAULT_FIXTURE_DIR,
            "spec_dir": DEFAULT_SPEC_DIR,
            "test_filename_template": DEFAULT_TEST_FILENAME_TEMPLATE,
            "fixture_filename_template": DEFAULT_FIXTURE_FILENAME_TEMPLATE,
            "spec_filename_template": DEFAULT_SPEC_FILENAME_TEMPLATE,
            "branch_name_template": DEFAULT_BRANCH_NAME_TEMPLATE,
            "pr_title_template": DEFAULT_PR_TITLE_TEMPLATE,
            "commit_fixture": True,
            "commit_test": True,
            "commit_spec": True,
        }
    return {
        "repository_full_name": config.repository_full_name,
        "base_branch": config.base_branch,
        "test_dir": config.test_dir,
        "fixture_dir": config.fixture_dir,
        "spec_dir": config.spec_dir,
        "test_filename_template": config.test_filename_template,
        "fixture_filename_template": config.fixture_filename_template,
        "spec_filename_template": config.spec_filename_template,
        "branch_name_template": config.branch_name_template,
        "pr_title_template": config.pr_title_template,
        "commit_fixture": config.commit_fixture,
        "commit_test": config.commit_test,
        "commit_spec": config.commit_spec,
    }


_ALLOWED_SETUP_ACTIONS = frozenset({"install", "update", "request"})


def _ensure_github_app_configured(settings: Settings, *, require_oauth: bool = True) -> None:
    missing: List[str] = []
    if not settings.github_app_id:
        missing.append("AGENTREPLAY_INGEST_GITHUB_APP_ID")
    if not settings.github_app_slug:
        missing.append("AGENTREPLAY_INGEST_GITHUB_APP_SLUG")
    if not settings.github_app_private_key:
        missing.append("AGENTREPLAY_INGEST_GITHUB_APP_PRIVATE_KEY")
    if not settings.github_state_secret:
        missing.append("AGENTREPLAY_INGEST_GITHUB_STATE_SECRET")
    if require_oauth:
        if not settings.github_app_client_id:
            missing.append("AGENTREPLAY_INGEST_GITHUB_APP_CLIENT_ID")
        if not settings.github_app_client_secret:
            missing.append("AGENTREPLAY_INGEST_GITHUB_APP_CLIENT_SECRET")
    if missing:
        raise GitHubConfigError(
            f"GitHub App integration is missing required configuration: {', '.join(missing)}"
        )


async def create_install_url(
    session: AsyncSession,
    *,
    project: Project,
    owner_email: str,
    settings: Settings,
) -> str:
    _ensure_github_app_configured(settings, require_oauth=True)
    secret = _state_secret(settings)
    nonce = secrets.token_urlsafe(24)
    now_dt = datetime.now(timezone.utc)
    expires_dt = now_dt + timedelta(minutes=15)
    session.add(
        GitHubInstallState(
            nonce=nonce,
            project_id=project.id,
            owner_email=owner_email.strip().lower(),
            expires_at=expires_dt,
            created_at=now_dt,
        )
    )
    await session.flush()
    state = sign_install_state(
        project_id=project.id,
        owner_email=owner_email,
        nonce=nonce,
        exp=int(expires_dt.timestamp()),
        secret=secret,
    )
    await record_audit(
        session,
        project_id=project.id,
        actor=owner_email.strip().lower(),
        action="install_initiated",
    )
    slug = quote(str(settings.github_app_slug), safe="")
    return f"https://github.com/apps/{slug}/installations/new?state={quote(state, safe='')}"


async def complete_install_callback(
    session: AsyncSession,
    *,
    project: Project,
    owner_email: str,
    installation_id: int,
    setup_action: str,
    state: str,
    settings: Settings,
    code: Optional[str] = None,
    client: Optional[GitHubAppClient] = None,
) -> GitHubInstallation:
    if setup_action not in _ALLOWED_SETUP_ACTIONS:
        raise GitHubValidationError("setup_action must be 'install', 'update', or 'request'")
    if installation_id <= 0:
        raise GitHubValidationError("installation_id must be a positive integer")

    requires_oauth = setup_action in {"install", "update"}
    _ensure_github_app_configured(settings, require_oauth=requires_oauth)
    if requires_oauth and (not code or not code.strip()):
        raise GitHubAuthError("Missing GitHub OAuth authorization code")

    secret = _state_secret(settings)
    payload = verify_install_state(state, secret)
    normalized_email = owner_email.strip().lower()
    if payload["project_id"] != project.id or payload["owner_email"] != normalized_email:
        raise GitHubAuthError("Installation state does not match the current project or user")

    now_dt = datetime.now(timezone.utc)
    consume_stmt = (
        update(GitHubInstallState)
        .where(
            GitHubInstallState.nonce == payload["nonce"],
            GitHubInstallState.project_id == project.id,
            GitHubInstallState.owner_email == normalized_email,
            GitHubInstallState.consumed_at.is_(None),
            GitHubInstallState.expires_at >= now_dt,
        )
        .values(consumed_at=now_dt)
    )
    consume_result = await session.execute(consume_stmt)
    if consume_result.rowcount != 1:
        state_row = await session.scalar(
            select(GitHubInstallState).where(GitHubInstallState.nonce == payload["nonce"])
        )
        if (
            state_row is None
            or state_row.project_id != project.id
            or state_row.owner_email != normalized_email
        ):
            raise GitHubAuthError("Unknown installation state token")
        if state_row.consumed_at is not None:
            raise GitHubAuthError("Installation state token has already been used")
        exp_dt = _aware(state_row.expires_at)
        if exp_dt is None or exp_dt < now_dt:
            raise GitHubAuthError("Installation state token has expired")
        raise GitHubAuthError("Installation state token could not be consumed")
    await session.commit()

    gh = client or GitHubAppClient(settings)
    existing = await get_installation_for_project(session, project.id)

    if setup_action == "request":
        if existing is None:
            existing = GitHubInstallation(
                id=str(uuid.uuid4()),
                project_id=project.id,
                installation_id=installation_id,
                app_id=str(settings.github_app_id),
                status="pending_approval",
                installed_by_email=normalized_email,
                installed_at=now_dt,
                updated_at=now_dt,
            )
            session.add(existing)
        else:
            existing.installation_id = installation_id
            existing.app_id = str(settings.github_app_id)
            existing.status = "pending_approval"
            existing.revoked_at = None
            existing.revoked_by_email = None
            existing.installed_by_email = normalized_email
            existing.updated_at = now_dt
        await session.flush()
        await record_audit(
            session,
            project_id=project.id,
            actor=normalized_email,
            action="install_requested",
            installation_id=installation_id,
        )
        return existing

    has_access = await gh.verify_user_has_installation(
        code=str(code), installation_id=installation_id
    )
    if not has_access:
        await record_audit(
            session,
            project_id=project.id,
            actor=normalized_email,
            action="auth_denied",
            installation_id=installation_id,
            details={"reason": "user_lacks_installation_access"},
        )
        await session.commit()
        raise GitHubPermissionError(
            "Signed-in GitHub user does not have access to this installation"
        )

    inst_data = await gh.get_installation(installation_id)
    account = inst_data.get("account") or {}
    permissions = inst_data.get("permissions") or {}
    repo_selection = str(inst_data.get("repository_selection") or "selected")
    status_val = "suspended" if inst_data.get("suspended_at") else "active"

    token = await gh.create_installation_token(
        installation_id, permissions={"metadata": "read"}
    )
    repos = await gh.list_installation_repositories(token)
    repo_names = [str(r["full_name"]) for r in repos if r.get("full_name")]

    if existing is None:
        existing = GitHubInstallation(
            id=str(uuid.uuid4()),
            project_id=project.id,
            installation_id=installation_id,
            app_id=str(settings.github_app_id),
            account_login=account.get("login"),
            account_type=account.get("type"),
            repository_selection=repo_selection,
            permissions=permissions,
            repositories=repo_names,
            status=status_val,
            installed_by_email=normalized_email,
            installed_at=now_dt,
            revoked_at=None,
            revoked_by_email=None,
            updated_at=now_dt,
        )
        session.add(existing)
    else:
        existing.installation_id = installation_id
        existing.app_id = str(settings.github_app_id)
        existing.account_login = account.get("login")
        existing.account_type = account.get("type")
        existing.repository_selection = repo_selection
        existing.permissions = permissions
        existing.repositories = repo_names
        existing.status = status_val
        existing.installed_by_email = normalized_email
        existing.installed_at = now_dt
        existing.revoked_at = None
        existing.revoked_by_email = None
        existing.updated_at = now_dt

    config = await get_config_for_project(session, project.id)
    if config is not None and config.repository_full_name:
        authorized_lower = {name.lower(): name for name in repo_names}
        if config.repository_full_name.lower() not in authorized_lower:
            config.repository_full_name = None

    await session.flush()
    await record_audit(
        session,
        project_id=project.id,
        actor=normalized_email,
        action="install_updated" if setup_action == "update" else "install_connected",
        installation_id=installation_id,
        details={
            "account_login": existing.account_login,
            "repository_selection": repo_selection,
            "permissions": permissions,
            "repository_count": len(repo_names),
        },
    )
    return existing


def _ensure_installation_active(inst: Optional[GitHubInstallation]) -> GitHubInstallation:
    if inst is None:
        raise GitHubNotConnectedError("GitHub App is not installed for this project")
    if inst.status == "revoked" or inst.revoked_at is not None:
        raise GitHubRevokedError("GitHub App access has been revoked for this project")
    if inst.status == "pending_approval":
        raise GitHubPermissionError(
            "GitHub App installation is awaiting organization admin approval"
        )
    if inst.status == "suspended":
        raise GitHubPermissionError("GitHub App installation is suspended")
    return inst


async def refresh_installation_repositories(
    session: AsyncSession,
    *,
    project: Project,
    settings: Settings,
    client: Optional[GitHubAppClient] = None,
) -> Tuple[GitHubInstallation, List[Dict[str, Any]]]:
    inst = _ensure_installation_active(await get_installation_for_project(session, project.id))
    gh = client or GitHubAppClient(settings)
    inst_data = await gh.get_installation(inst.installation_id)
    if inst_data.get("suspended_at"):
        inst.status = "suspended"
        inst.updated_at = datetime.now(timezone.utc)
        await session.commit()
        raise GitHubPermissionError("GitHub App installation is suspended")

    inst.permissions = inst_data.get("permissions") or {}
    inst.repository_selection = str(
        inst_data.get("repository_selection") or inst.repository_selection
    )
    token = await gh.create_installation_token(
        inst.installation_id, permissions={"metadata": "read"}
    )
    repos = await gh.list_installation_repositories(token)
    inst.repositories = [str(r["full_name"]) for r in repos if r.get("full_name")]
    inst.updated_at = datetime.now(timezone.utc)
    await session.flush()
    return inst, repos


async def validate_project_repo_access(
    session: AsyncSession,
    *,
    project: Project,
    repository_full_name: str,
    actor: str,
    settings: Settings,
    client: Optional[GitHubAppClient] = None,
) -> Tuple[GitHubInstallation, str]:
    validated_repo = validate_repo_full_name(repository_full_name)
    inst = _ensure_installation_active(await get_installation_for_project(session, project.id))
    gh = client or GitHubAppClient(settings)

    inst_data = await gh.get_installation(inst.installation_id)
    if inst_data.get("suspended_at"):
        inst.status = "suspended"
        inst.updated_at = datetime.now(timezone.utc)
        await record_audit(
            session,
            project_id=project.id,
            actor=actor,
            action="auth_denied",
            installation_id=inst.installation_id,
            repository_full_name=validated_repo,
            details={"reason": "installation_suspended"},
        )
        await session.commit()
        raise GitHubPermissionError("GitHub App installation is suspended")

    permissions = inst_data.get("permissions") or {}
    inst.permissions = permissions
    inst.repository_selection = str(
        inst_data.get("repository_selection") or inst.repository_selection
    )

    missing = missing_required_permissions(permissions)
    if missing:
        await record_audit(
            session,
            project_id=project.id,
            actor=actor,
            action="permission_denied",
            installation_id=inst.installation_id,
            repository_full_name=validated_repo,
            details={"missing_permissions": missing, "granted_permissions": permissions},
        )
        await session.commit()
        raise GitHubPermissionError(
            f"GitHub App installation is missing required permissions: {', '.join(missing)}"
        )

    list_token = await gh.create_installation_token(
        inst.installation_id, permissions={"metadata": "read"}
    )
    repos = await gh.list_installation_repositories(list_token)
    repo_names = [str(r["full_name"]) for r in repos if r.get("full_name")]
    inst.repositories = repo_names
    inst.updated_at = datetime.now(timezone.utc)

    by_lower = {name.lower(): name for name in repo_names}
    canonical = by_lower.get(validated_repo.lower())
    if canonical is None:
        await record_audit(
            session,
            project_id=project.id,
            actor=actor,
            action="auth_denied",
            installation_id=inst.installation_id,
            repository_full_name=validated_repo,
            details={"reason": "repository_not_authorized"},
        )
        await session.commit()
        raise GitHubPermissionError(
            f"Repository '{validated_repo}' is not authorized on this GitHub App installation"
        )

    await session.flush()
    return inst, canonical


async def save_project_github_config(
    session: AsyncSession,
    *,
    project: Project,
    actor: str,
    settings: Settings,
    repository_full_name: Optional[str],
    base_branch: Optional[str],
    test_dir: str,
    fixture_dir: str,
    spec_dir: str,
    test_filename_template: str,
    fixture_filename_template: str,
    spec_filename_template: str,
    branch_name_template: str,
    pr_title_template: str,
    commit_fixture: bool,
    commit_test: bool,
    commit_spec: bool,
    client: Optional[GitHubAppClient] = None,
) -> GitHubProjectConfig:
    if not (commit_fixture or commit_test or commit_spec):
        raise GitHubValidationError(
            "At least one artifact (fixture, test, or spec) must be enabled for commit"
        )

    clean_test_dir = normalize_relative_dir(test_dir, field_name="test_dir")
    clean_fixture_dir = normalize_relative_dir(fixture_dir, field_name="fixture_dir")
    clean_spec_dir = normalize_relative_dir(spec_dir, field_name="spec_dir")
    clean_test_tpl = validate_filename_template(test_filename_template, kind="test")
    clean_fixture_tpl = validate_filename_template(fixture_filename_template, kind="fixture")
    clean_spec_tpl = validate_filename_template(spec_filename_template, kind="spec")
    clean_branch_tpl = validate_branch_template(branch_name_template)
    clean_title_tpl = validate_pr_title_template(pr_title_template)
    clean_base_branch = (
        validate_branch_name(base_branch, field_name="base_branch")
        if base_branch and base_branch.strip()
        else None
    )

    canonical_repo: Optional[str] = None
    if repository_full_name and repository_full_name.strip():
        _, canonical_repo = await validate_project_repo_access(
            session,
            project=project,
            repository_full_name=repository_full_name.strip(),
            actor=actor,
            settings=settings,
            client=client,
        )

    config = await get_config_for_project(session, project.id)
    now_dt = datetime.now(timezone.utc)
    if config is None:
        config = GitHubProjectConfig(project_id=project.id)
        session.add(config)

    config.repository_full_name = canonical_repo
    config.base_branch = clean_base_branch
    config.test_dir = clean_test_dir
    config.fixture_dir = clean_fixture_dir
    config.spec_dir = clean_spec_dir
    config.test_filename_template = clean_test_tpl
    config.fixture_filename_template = clean_fixture_tpl
    config.spec_filename_template = clean_spec_tpl
    config.branch_name_template = clean_branch_tpl
    config.pr_title_template = clean_title_tpl
    config.commit_fixture = bool(commit_fixture)
    config.commit_test = bool(commit_test)
    config.commit_spec = bool(commit_spec)
    config.updated_at = now_dt

    await session.flush()
    await record_audit(
        session,
        project_id=project.id,
        actor=actor,
        action="repo_configured",
        repository_full_name=canonical_repo,
        details={
            "base_branch": clean_base_branch,
            "test_dir": clean_test_dir,
            "fixture_dir": clean_fixture_dir,
            "spec_dir": clean_spec_dir,
        },
    )
    return config


async def revoke_github_access(
    session: AsyncSession,
    *,
    project: Project,
    actor: str,
    settings: Settings,
    uninstall_on_github: bool = False,
    client: Optional[GitHubAppClient] = None,
) -> GitHubInstallation:
    inst = await get_installation_for_project(session, project.id)
    if inst is None:
        raise GitHubNotConnectedError("GitHub App is not installed for this project")

    now_dt = datetime.now(timezone.utc)
    already_revoked = inst.status == "revoked"
    inst.status = "revoked"
    inst.revoked_at = inst.revoked_at or now_dt
    inst.revoked_by_email = inst.revoked_by_email or actor
    inst.updated_at = now_dt
    await session.flush()

    github_uninstalled = False
    if uninstall_on_github and settings.github_app_configured:
        other_active = await session.scalar(
            select(GitHubInstallation).where(
                GitHubInstallation.installation_id == inst.installation_id,
                GitHubInstallation.project_id != project.id,
                GitHubInstallation.status != "revoked",
            )
        )
        if other_active is None:
            gh = client or GitHubAppClient(settings)
            try:
                await gh.delete_installation(inst.installation_id)
                github_uninstalled = True
            except Exception:
                github_uninstalled = False

    if not already_revoked or github_uninstalled:
        await record_audit(
            session,
            project_id=project.id,
            actor=actor,
            action="access_revoked",
            installation_id=inst.installation_id,
            details={"github_uninstalled": github_uninstalled},
        )
    return inst


async def handle_github_webhook(
    session: AsyncSession,
    *,
    event: str,
    signature_header: Optional[str],
    raw_body: bytes,
    settings: Settings,
) -> Dict[str, Any]:
    if not verify_webhook_signature(
        raw_body, signature_header, settings.github_app_webhook_secret
    ):
        raise GitHubAuthError("Invalid GitHub webhook signature")

    payload = json.loads(raw_body.decode("utf-8"))
    action = str(payload.get("action") or "")
    inst_obj = payload.get("installation") or {}
    inst_id = inst_obj.get("id")
    if inst_id is None:
        return {"handled": False, "reason": "no_installation_id"}

    rows = list(
        await session.scalars(
            select(GitHubInstallation).where(
                GitHubInstallation.installation_id == int(inst_id)
            )
        )
    )
    now_dt = datetime.now(timezone.utc)

    for inst in rows:
        if event == "installation":
            if action == "deleted":
                inst.status = "revoked"
                inst.revoked_at = now_dt
                inst.revoked_by_email = "github_webhook"
                inst.updated_at = now_dt
                await record_audit(
                    session,
                    project_id=inst.project_id,
                    actor="github_webhook",
                    action="webhook_uninstalled",
                    installation_id=int(inst_id),
                )
            elif action == "suspend":
                if inst.status != "revoked":
                    inst.status = "suspended"
                inst.updated_at = now_dt
                await record_audit(
                    session,
                    project_id=inst.project_id,
                    actor="github_webhook",
                    action="webhook_suspended",
                    installation_id=int(inst_id),
                )
            elif action == "unsuspend":
                if inst.revoked_at is None:
                    inst.status = "active"
                inst.updated_at = now_dt
                await record_audit(
                    session,
                    project_id=inst.project_id,
                    actor="github_webhook",
                    action="webhook_unsuspended",
                    installation_id=int(inst_id),
                )
            elif action == "new_permissions_accepted":
                perms = inst_obj.get("permissions") or {}
                inst.permissions = perms
                inst.updated_at = now_dt
                await record_audit(
                    session,
                    project_id=inst.project_id,
                    actor="github_webhook",
                    action="webhook_permissions_updated",
                    installation_id=int(inst_id),
                    details={"permissions": perms},
                )
        elif event == "installation_repositories":
            current = set(inst.repositories or [])
            added = [
                str(r["full_name"])
                for r in (payload.get("repositories_added") or [])
                if r.get("full_name")
            ]
            removed = [
                str(r["full_name"])
                for r in (payload.get("repositories_removed") or [])
                if r.get("full_name")
            ]
            current.update(added)
            removed_lower = {r.lower() for r in removed}
            current = {r for r in current if r.lower() not in removed_lower}
            inst.repositories = sorted(current)
            if payload.get("repository_selection"):
                inst.repository_selection = str(payload["repository_selection"])
            inst.updated_at = now_dt

            if removed_lower:
                cfg = await get_config_for_project(session, inst.project_id)
                if cfg and cfg.repository_full_name and cfg.repository_full_name.lower() in removed_lower:
                    cfg.repository_full_name = None

            await record_audit(
                session,
                project_id=inst.project_id,
                actor="github_webhook",
                action="webhook_repos_updated",
                installation_id=int(inst_id),
                details={"added": added, "removed": removed},
            )

    await session.flush()
    return {"handled": True, "affected_projects": len(rows), "event": event, "action": action}


def _resolve_viewer_base_url(
    settings: Settings, explicit_viewer_base_url: Optional[str]
) -> Optional[str]:
    if settings.viewer_public_url:
        return settings.viewer_public_url.rstrip("/")
    if explicit_viewer_base_url:
        candidate = explicit_viewer_base_url.strip().rstrip("/")
        if candidate in settings.cors_origin_list:
            return candidate
    if settings.cors_origin_list:
        return settings.cors_origin_list[0].rstrip("/")
    return None


def _build_pr_body(
    *,
    run: Run,
    entrypoint: str,
    assertion_spec: Optional[dict],
    files_committed: List[str],
    test_path: str,
    viewer_base_url: Optional[str],
) -> str:
    diagnosis = run.diagnosis or {}
    failure_class = diagnosis.get("failure_class") or run.failure_class or "unclassified"
    culprit_span_id = diagnosis.get("culprit_span_id") or run.root_span_id
    diagnosis_text = str(diagnosis.get("text") or "").strip()

    if viewer_base_url:
        trace_link = f"[View Trace]({viewer_base_url}/runs/{run.id})"
        diagnosis_link = f"[View Diagnosis]({viewer_base_url}/runs/{run.id}#diagnosis)"
        culprit_link = (
            f"[`{culprit_span_id}`]({viewer_base_url}/runs/{run.id}#span-{culprit_span_id})"
            if culprit_span_id
            else "N/A"
        )
    else:
        trace_link = f"`/runs/{run.id}` (`GET /v1/runs/{run.id}`)"
        diagnosis_link = f"`/runs/{run.id}#diagnosis`"
        culprit_link = f"`{culprit_span_id}`" if culprit_span_id else "N/A"

    lines = [
        "## AgentReplay Regression Test",
        "",
        f"Automated regression test generated from classified failure run `{run.id}`.",
        "",
        f"- **Trace:** {trace_link}",
        f"- **Diagnosis:** {diagnosis_link}",
        f"- **Failure Class:** `{failure_class}`",
        f"- **Culprit Span:** {culprit_link}",
        f"- **Entrypoint:** `{entrypoint}`",
    ]
    if run.framework:
        lines.append(f"- **Framework:** `{run.framework}`")
    if run.agent_version:
        lines.append(f"- **Agent Version:** `{run.agent_version}`")

    if diagnosis_text:
        lines.extend(["", "### Classifier Diagnosis", "", diagnosis_text])

    if assertion_spec:
        lines.extend(["", "### Assertion Spec", ""])
        if assertion_spec.get("rationale"):
            lines.append(f"> {assertion_spec['rationale']}")
            lines.append("")
        lines.append(f"- `no_exception`: `{bool(assertion_spec.get('no_exception', True))}`")
        lines.append(
            f"- `must_call_tools`: `{assertion_spec.get('must_call_tools') or []}`"
        )
        lines.append(
            f"- `must_not_call_tools`: `{assertion_spec.get('must_not_call_tools') or []}`"
        )
        if assertion_spec.get("max_steps") is not None:
            lines.append(f"- `max_steps`: `{assertion_spec['max_steps']}`")
        if assertion_spec.get("semantic_rubric"):
            lines.append(f"- `semantic_rubric`: {assertion_spec['semantic_rubric']}")

    lines.extend(["", "### Files Committed", ""])
    for path in files_committed:
        lines.append(f"- `{path}`")

    lines.extend(
        [
            "",
            "### Run Locally",
            "",
            "```bash",
            f"pytest {test_path}",
            "```",
            "",
            _pr_marker(run.id, run.project_id),
        ]
    )
    return "\n".join(lines)


def _render_spec_json(
    *,
    run: Run,
    entrypoint: str,
    assertion_spec: Optional[dict],
) -> str:
    diagnosis = run.diagnosis or {}
    payload = {
        "schema_version": 1,
        "run_id": run.id,
        "project_id": run.project_id,
        "failure_class": diagnosis.get("failure_class") or run.failure_class,
        "culprit_span_id": diagnosis.get("culprit_span_id") or run.root_span_id,
        "entrypoint": entrypoint,
        "assertion_spec": assertion_spec,
    }
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


async def _upsert_pr_record(
    session: AsyncSession,
    *,
    project_id: str,
    run_id: str,
    repository_full_name: str,
    branch_name: str,
    base_branch: str,
    pr_number: Optional[int],
    pr_url: Optional[str],
    pr_state: str,
    entrypoint: str,
    fixture_path: str,
    test_path: str,
    spec_path: str,
    files_sha256: str,
    content_sha256: str,
    last_commit_sha: Optional[str],
    last_error: Optional[str],
    created_by: Optional[str],
) -> GeneratedTestPR:
    table = GeneratedTestPR.__table__
    now_dt = datetime.now(timezone.utc)
    stmt = crud._insert(session, table).values(
        id=str(uuid.uuid4()),
        project_id=project_id,
        run_id=run_id,
        repository_full_name=repository_full_name,
        branch_name=branch_name,
        base_branch=base_branch,
        pr_number=pr_number,
        pr_url=pr_url,
        pr_state=pr_state,
        entrypoint=entrypoint,
        fixture_path=fixture_path,
        test_path=test_path,
        spec_path=spec_path,
        files_sha256=files_sha256,
        content_sha256=content_sha256,
        last_commit_sha=last_commit_sha,
        last_error=last_error,
        created_by=created_by,
        created_at=now_dt,
        updated_at=now_dt,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[table.c.project_id, table.c.run_id, table.c.repository_full_name],
        set_={
            "branch_name": branch_name,
            "base_branch": base_branch,
            "pr_number": pr_number,
            "pr_url": pr_url,
            "pr_state": pr_state,
            "entrypoint": entrypoint,
            "fixture_path": fixture_path,
            "test_path": test_path,
            "spec_path": spec_path,
            "files_sha256": files_sha256,
            "content_sha256": content_sha256,
            "last_commit_sha": last_commit_sha,
            "last_error": last_error,
            "updated_at": now_dt,
        },
    )
    await session.execute(stmt)
    await session.flush()
    row = await session.scalar(
        select(GeneratedTestPR)
        .where(
            GeneratedTestPR.project_id == project_id,
            GeneratedTestPR.run_id == run_id,
            GeneratedTestPR.repository_full_name == repository_full_name,
        )
        .execution_options(populate_existing=True)
    )
    return row


def _select_matching_pr(
    open_prs: List[Dict[str, Any]],
    *,
    stored_pr_number: Optional[int],
    marker: str,
) -> Optional[Dict[str, Any]]:
    for pr in open_prs:
        if stored_pr_number and pr.get("number") == stored_pr_number:
            return pr
    for pr in open_prs:
        if marker in str(pr.get("body") or ""):
            return pr
    return None


async def _find_existing_open_pr(
    gh: GitHubAppClient,
    *,
    token: str,
    owner: str,
    repo_name: str,
    branch_name: str,
    stored_pr_number: Optional[int],
    run_id: str,
    project_id: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    open_prs = await gh.list_open_pulls_for_head(
        token, owner, repo_name, head_owner=owner, branch=branch_name
    )
    marker = _pr_marker(run_id, project_id)
    if open_prs:
        matched = _select_matching_pr(
            open_prs, stored_pr_number=stored_pr_number, marker=marker
        )
        if matched is not None:
            return matched, "open"
        raise GitHubConflictError(
            f"Branch '{branch_name}' already has an unrelated open pull request not managed by AgentReplay"
        )

    if stored_pr_number:
        try:
            existing = await gh.get_pull(token, owner, repo_name, stored_pr_number)
            if existing.get("state") == "open":
                head_ref = str((existing.get("head") or {}).get("ref") or "")
                if head_ref == branch_name or marker in str(existing.get("body") or ""):
                    return existing, "open"
                raise GitHubConflictError(
                    f"Stored pull request #{stored_pr_number} does not match branch '{branch_name}' or AgentReplay marker"
                )
            if existing.get("merged"):
                return None, "merged"
            return None, "closed"
        except GitHubConflictError:
            raise
        except Exception:
            return None, None
    return None, None


async def _commit_files_if_changed(
    gh: GitHubAppClient,
    *,
    token: str,
    owner: str,
    repo_name: str,
    branch_name: str,
    parent_sha: str,
    files_to_commit: Dict[str, str],
    commit_message: str,
) -> Tuple[str, bool]:
    current_sha = parent_sha
    for attempt in range(3):
        commit_obj = await gh.get_commit(token, owner, repo_name, current_sha)
        base_tree_sha = str(commit_obj["tree"]["sha"])
        tree_obj = await gh.get_tree(token, owner, repo_name, base_tree_sha, recursive=True)
        existing_blobs = {
            str(entry["path"]): str(entry["sha"])
            for entry in (tree_obj.get("tree") or [])
            if entry.get("type") == "blob" and entry.get("path") and entry.get("sha")
        }

        changed_files: Dict[str, str] = {}
        for path, content in files_to_commit.items():
            desired_sha = _git_blob_sha1(content)
            if existing_blobs.get(path) != desired_sha:
                changed_files[path] = content

        if not changed_files:
            return current_sha, False

        tree_entries: List[Dict[str, Any]] = []
        for path, content in sorted(changed_files.items()):
            blob_sha = await gh.create_blob(token, owner, repo_name, content)
            tree_entries.append(
                {"path": path, "mode": "100644", "type": "blob", "sha": blob_sha}
            )

        new_tree_sha = await gh.create_tree(token, owner, repo_name, base_tree_sha, tree_entries)
        new_commit_sha = await gh.create_commit(
            token,
            owner,
            repo_name,
            message=commit_message,
            tree_sha=new_tree_sha,
            parent_shas=[current_sha],
        )
        try:
            await gh.update_ref(
                token, owner, repo_name, branch_name, new_commit_sha, force=False
            )
            return new_commit_sha, True
        except GitHubConflictError:
            if attempt == 2:
                raise
            latest_ref = await gh.get_ref(token, owner, repo_name, branch_name)
            if latest_ref is None:
                raise
            current_sha = str(latest_ref["object"]["sha"])
    return current_sha, False


def validate_run_eligible_for_pr(run: Run, entrypoint: str) -> None:
    validate_entrypoint_shape(entrypoint)
    if run.status not in ("failure", "halted"):
        raise RunNotFailedError(
            f"Run '{run.id}' has status '{run.status}'; only failed or halted runs can open a regression PR"
        )
    if run.classification_status != "done" and (run.diagnosis or {}).get("assertion_spec") is None:
        raise RunNotClassifiedError(run.id)


async def open_pr_for_run(
    session: AsyncSession,
    *,
    project: Project,
    run: Run,
    entrypoint: str,
    actor: str,
    settings: Settings,
    repository_full_name: Optional[str] = None,
    base_branch_override: Optional[str] = None,
    viewer_base_url: Optional[str] = None,
    client: Optional[GitHubAppClient] = None,
    generate_fn: Callable[[str, str, Optional[str], Settings], AssertionSpec] = generate_assertion_spec,
) -> OpenPRResult:
    validate_run_eligible_for_pr(run, entrypoint)

    config = await get_config_for_project(session, project.id)
    cfg_dict = resolved_config_dict(config)
    requested_repo = (
        repository_full_name.strip()
        if repository_full_name and repository_full_name.strip()
        else cfg_dict["repository_full_name"]
    )
    if not requested_repo:
        raise GitHubConfigError(
            "No target GitHub repository is configured for this project"
        )

    gh = client or GitHubAppClient(settings)
    lock = _pr_lock(project.id, run.id, validate_repo_full_name(requested_repo))
    async with lock:
        inst, canonical_repo = await validate_project_repo_access(
            session,
            project=project,
            repository_full_name=requested_repo,
            actor=actor,
            settings=settings,
            client=gh,
        )
        owner, repo_name = split_repo_full_name(canonical_repo)
        token = await gh.create_installation_token(
            inst.installation_id,
            repositories=[repo_name],
            permissions={"contents": "write", "pull_requests": "write"},
        )

        repo_info = await gh.get_repository(token, owner, repo_name)
        base_branch_raw = (
            base_branch_override.strip()
            if base_branch_override and base_branch_override.strip()
            else (cfg_dict["base_branch"] or repo_info.get("default_branch") or "main")
        )
        base_branch = validate_branch_name(str(base_branch_raw), field_name="base_branch")

        base_ref = await gh.get_ref(token, owner, repo_name, base_branch)
        if base_ref is None:
            raise GitHubConflictError(
                f"Base branch '{base_branch}' does not exist in {canonical_repo}"
            )
        base_sha = str(base_ref["object"]["sha"])

        slug = slugify_run_id(run.id)
        test_dir = cfg_dict["test_dir"]
        fixture_dir = cfg_dict["fixture_dir"]
        spec_dir = cfg_dict["spec_dir"]

        prelim_ctx = build_template_context(
            run_id=run.id,
            slug=slug,
            failure_class=run.failure_class,
            project_id=project.id,
        )
        fixture_filename = render_template(cfg_dict["fixture_filename_template"], prelim_ctx)
        fixture_stem = fixture_filename[:-3]

        if fixture_dir == test_dir:
            init_path = join_repo_path(test_dir, "__init__.py")
            has_init = bool(test_dir) and await gh.file_exists_on_ref(
                token, owner, repo_name, init_path, base_branch
            )
            fixture_module = (
                f"{fixture_dir.replace('/', '.')}.{fixture_stem}" if has_init else fixture_stem
            )
        else:
            fixture_module = (
                f"{fixture_dir.replace('/', '.')}.{fixture_stem}" if fixture_dir else fixture_stem
            )

        generated = await generate_test_files_for_run(
            run,
            entrypoint,
            session,
            settings,
            generate_fn=generate_fn,
            fixture_module=fixture_module,
        )

        final_fc = (generated.assertion_spec or {}).get("failure_class") or run.failure_class
        ctx = build_template_context(
            run_id=run.id,
            slug=slug,
            failure_class=final_fc,
            project_id=project.id,
        )
        test_filename = render_template(cfg_dict["test_filename_template"], ctx)
        spec_filename = render_template(cfg_dict["spec_filename_template"], ctx)
        branch_name = validate_branch_name(
            render_template(cfg_dict["branch_name_template"], ctx),
            field_name="branch_name_template",
        )
        pr_title = render_template(cfg_dict["pr_title_template"], ctx).strip()[:256]

        fixture_path = join_repo_path(fixture_dir, fixture_filename)
        test_path = join_repo_path(test_dir, test_filename)
        spec_path = join_repo_path(spec_dir, spec_filename)
        spec_source = _render_spec_json(
            run=run, entrypoint=entrypoint, assertion_spec=generated.assertion_spec
        )

        files_to_commit: Dict[str, str] = {}
        if cfg_dict["commit_fixture"]:
            files_to_commit[fixture_path] = generated.fixture_source
        if cfg_dict["commit_test"]:
            files_to_commit[test_path] = generated.test_source
        if cfg_dict["commit_spec"]:
            files_to_commit[spec_path] = spec_source

        resolved_viewer = _resolve_viewer_base_url(settings, viewer_base_url)
        pr_body = _build_pr_body(
            run=run,
            entrypoint=entrypoint,
            assertion_spec=generated.assertion_spec,
            files_committed=sorted(files_to_commit.keys()),
            test_path=test_path,
            viewer_base_url=resolved_viewer,
        )

        files_sha256 = _sha256_json(files_to_commit)
        content_sha256 = _sha256_json(
            {
                "files": files_to_commit,
                "title": pr_title,
                "body": pr_body,
                "base_branch": base_branch,
            }
        )

        existing_record = await session.scalar(
            select(GeneratedTestPR).where(
                GeneratedTestPR.project_id == project.id,
                GeneratedTestPR.run_id == run.id,
                GeneratedTestPR.repository_full_name == canonical_repo,
            )
        )

        existing_open_pr, prior_state = await _find_existing_open_pr(
            gh,
            token=token,
            owner=owner,
            repo_name=repo_name,
            branch_name=branch_name,
            stored_pr_number=existing_record.pr_number if existing_record else None,
            run_id=run.id,
            project_id=project.id,
        )

        commit_sha: Optional[str] = existing_record.last_commit_sha if existing_record else None
        try:
            branch_ref = await gh.get_ref(token, owner, repo_name, branch_name)
            if branch_ref is None:
                try:
                    created_ref = await gh.create_ref(
                        token, owner, repo_name, branch_name, base_sha
                    )
                    parent_sha = str(created_ref["object"]["sha"])
                except GitHubConflictError:
                    refetched = await gh.get_ref(token, owner, repo_name, branch_name)
                    if refetched is None:
                        raise
                    parent_sha = str(refetched["object"]["sha"])
            elif existing_open_pr is None and prior_state in {"closed", "merged"}:
                await gh.update_ref(
                    token, owner, repo_name, branch_name, base_sha, force=True
                )
                parent_sha = base_sha
            else:
                parent_sha = str(branch_ref["object"]["sha"])

            commit_message = (
                f"test(agentreplay): add regression test for run {run.id}"
                if existing_open_pr is None
                else f"test(agentreplay): update regression test for run {run.id}"
            )
            commit_sha, committed_new = await _commit_files_if_changed(
                gh,
                token=token,
                owner=owner,
                repo_name=repo_name,
                branch_name=branch_name,
                parent_sha=parent_sha,
                files_to_commit=files_to_commit,
                commit_message=commit_message,
            )

            if existing_open_pr is not None:
                pr_number = int(existing_open_pr["number"])
                needs_pr_edit = (
                    existing_open_pr.get("title") != pr_title
                    or existing_open_pr.get("body") != pr_body
                )
                if needs_pr_edit:
                    pr_data = await gh.update_pull(
                        token,
                        owner,
                        repo_name,
                        pr_number,
                        title=pr_title,
                        body=pr_body,
                    )
                    action = "updated"
                else:
                    pr_data = existing_open_pr
                    action = "updated" if committed_new else "unchanged"
            else:
                if not committed_new and commit_sha == base_sha:
                    raise GitHubConflictError(
                        f"Generated files already match '{base_branch}'; no pull request changes are needed"
                    )
                try:
                    pr_data = await gh.create_pull(
                        token,
                        owner,
                        repo_name,
                        title=pr_title,
                        body=pr_body,
                        head=branch_name,
                        base=base_branch,
                    )
                    action = "created"
                except GitHubConflictError:
                    race_prs = await gh.list_open_pulls_for_head(
                        token, owner, repo_name, head_owner=owner, branch=branch_name
                    )
                    if not race_prs:
                        raise
                    matched_race_pr = _select_matching_pr(
                        race_prs,
                        stored_pr_number=existing_record.pr_number if existing_record else None,
                        marker=_pr_marker(run.id, project.id),
                    )
                    if matched_race_pr is None:
                        raise GitHubConflictError(
                            f"Branch '{branch_name}' already has an unrelated open pull request not managed by AgentReplay"
                        )
                    pr_data = await gh.update_pull(
                        token,
                        owner,
                        repo_name,
                        int(matched_race_pr["number"]),
                        title=pr_title,
                        body=pr_body,
                    )
                    action = "updated"

            pr_record = await _upsert_pr_record(
                session,
                project_id=project.id,
                run_id=run.id,
                repository_full_name=canonical_repo,
                branch_name=branch_name,
                base_branch=base_branch,
                pr_number=int(pr_data["number"]),
                pr_url=str(pr_data["html_url"]),
                pr_state="open",
                entrypoint=entrypoint,
                fixture_path=fixture_path,
                test_path=test_path,
                spec_path=spec_path,
                files_sha256=files_sha256,
                content_sha256=content_sha256,
                last_commit_sha=commit_sha,
                last_error=None,
                created_by=actor,
            )
            await record_audit(
                session,
                project_id=project.id,
                actor=actor,
                action=f"pr_{action}",
                installation_id=inst.installation_id,
                repository_full_name=canonical_repo,
                details={
                    "run_id": run.id,
                    "pr_number": pr_record.pr_number,
                    "pr_url": pr_record.pr_url,
                    "branch_name": branch_name,
                    "files": sorted(files_to_commit.keys()),
                    "commit_sha": commit_sha,
                },
            )
            return OpenPRResult(
                pr_record=pr_record,
                action=action,
                files_committed=sorted(files_to_commit.keys()),
                fixture_filename=fixture_filename,
                fixture_source=generated.fixture_source,
                test_filename=test_filename,
                test_source=generated.test_source,
                spec_filename=spec_filename,
                spec_source=spec_source,
                assertion_spec=generated.assertion_spec,
                pr_title=pr_title,
                pr_body=pr_body,
            )
        except Exception as exc:
            safe_error = redact_secrets(str(exc))[:500]
            await _upsert_pr_record(
                session,
                project_id=project.id,
                run_id=run.id,
                repository_full_name=canonical_repo,
                branch_name=branch_name,
                base_branch=base_branch,
                pr_number=existing_open_pr["number"] if existing_open_pr else (existing_record.pr_number if existing_record else None),
                pr_url=existing_open_pr["html_url"] if existing_open_pr else (existing_record.pr_url if existing_record else None),
                pr_state="open" if existing_open_pr else (existing_record.pr_state if existing_record else "failed"),
                entrypoint=entrypoint,
                fixture_path=fixture_path,
                test_path=test_path,
                spec_path=spec_path,
                files_sha256=files_sha256,
                content_sha256=content_sha256,
                last_commit_sha=commit_sha,
                last_error=safe_error,
                created_by=actor,
            )
            await record_audit(
                session,
                project_id=project.id,
                actor=actor,
                action="pr_failed",
                installation_id=inst.installation_id,
                repository_full_name=canonical_repo,
                details={"run_id": run.id, "branch_name": branch_name, "error": safe_error},
            )
            await session.commit()
            raise
