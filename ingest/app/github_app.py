from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .config import Settings

REQUIRED_APP_PERMISSIONS: Dict[str, str] = {
    "contents": "write",
    "pull_requests": "write",
}

_PERMISSION_RANK = {"none": 0, "read": 1, "write": 2, "admin": 3}

_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SAFE_DIR_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_PY_FILENAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\.py$")
_JSON_FILENAME_RE = re.compile(r"^[A-Za-z0-9_.-]+\.json$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z0-9_]+)\}")
_ALLOWED_PLACEHOLDERS = frozenset(
    {"run_id", "slug", "short_run_id", "failure_class", "project_id"}
)

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_TOKEN_RE = re.compile(r"(gh[pousr]_[A-Za-z0-9_]+|Bearer\s+[A-Za-z0-9._-]+)")
GITHUB_OAUTH_ACCESS_TOKEN_URL = "https://github.com/login/oauth/access_token"


class GitHubConfigError(Exception):
    pass


class GitHubValidationError(ValueError):
    pass


class GitHubAuthError(Exception):
    pass


class GitHubPermissionError(Exception):
    pass


class GitHubNotFoundError(Exception):
    pass


class GitHubConflictError(Exception):
    pass


class GitHubRateLimitError(Exception):
    def __init__(self, message: str, retry_after: Optional[int] = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class GitHubAPIError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def redact_secrets(text: str) -> str:
    return _TOKEN_RE.sub("[REDACTED]", text)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padded = encoded + "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _state_secret(settings: Settings) -> str:
    secret = settings.github_state_secret
    if not secret:
        raise GitHubConfigError(
            "AGENTREPLAY_INGEST_GITHUB_STATE_SECRET must be set to sign GitHub installation state"
        )
    return secret


def _normalize_pem(pem_text: str) -> bytes:
    cleaned = pem_text.strip().replace("\\n", "\n")
    return cleaned.encode("utf-8")


def build_app_jwt(
    app_id: str, private_key_pem: str, *, now: Optional[int] = None
) -> str:
    ts = int(time.time()) if now is None else int(now)
    header = {"alg": "RS256", "typ": "JWT"}
    payload = {"iat": ts - 60, "exp": ts + 540, "iss": str(app_id)}
    signing_input = (
        f"{_b64url_encode(json.dumps(header, separators=(',', ':')).encode('utf-8'))}."
        f"{_b64url_encode(json.dumps(payload, separators=(',', ':')).encode('utf-8'))}"
    )
    key = serialization.load_pem_private_key(_normalize_pem(private_key_pem), password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise GitHubConfigError("GitHub App private key must be an RSA private key")
    signature = key.sign(
        signing_input.encode("ascii"),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    return f"{signing_input}.{_b64url_encode(signature)}"


def sign_install_state(
    *,
    project_id: str,
    owner_email: str,
    nonce: str,
    exp: int,
    secret: str,
) -> str:
    payload = {
        "project_id": project_id,
        "owner_email": owner_email.strip().lower(),
        "nonce": nonce,
        "exp": int(exp),
    }
    encoded = _b64url_encode(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    sig = hmac.new(secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256).digest()
    return f"{encoded}.{_b64url_encode(sig)}"


def verify_install_state(
    token: str, secret: str, *, now: Optional[int] = None
) -> Dict[str, Any]:
    if not token or "." not in token:
        raise GitHubAuthError("Malformed installation state token")
    encoded, _, sig_b64 = token.partition(".")
    expected_sig = hmac.new(
        secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256
    ).digest()
    try:
        actual_sig = _b64url_decode(sig_b64)
    except Exception as exc:
        raise GitHubAuthError("Malformed installation state signature") from exc
    if not hmac.compare_digest(actual_sig, expected_sig):
        raise GitHubAuthError("Invalid installation state signature")
    try:
        payload = json.loads(_b64url_decode(encoded).decode("utf-8"))
    except Exception as exc:
        raise GitHubAuthError("Malformed installation state payload") from exc
    if not isinstance(payload, dict):
        raise GitHubAuthError("Malformed installation state payload")
    ts = int(time.time()) if now is None else int(now)
    exp = payload.get("exp")
    if not isinstance(exp, int) or exp < ts:
        raise GitHubAuthError("Installation state token has expired")
    for field in ("project_id", "owner_email", "nonce"):
        if not isinstance(payload.get(field), str) or not payload[field]:
            raise GitHubAuthError("Installation state token is missing required fields")
    return payload


def verify_webhook_signature(
    payload_body: bytes, signature_header: Optional[str], secret: Optional[str]
) -> bool:
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    digest = hmac.new(secret.encode("utf-8"), payload_body, hashlib.sha256).hexdigest()
    expected = f"sha256={digest}"
    return hmac.compare_digest(signature_header.strip(), expected)


def missing_required_permissions(permissions: Optional[Dict[str, Any]]) -> List[str]:
    perms = permissions or {}
    missing: List[str] = []
    for scope, needed in REQUIRED_APP_PERMISSIONS.items():
        granted = str(perms.get(scope, "none")).lower()
        if _PERMISSION_RANK.get(granted, 0) < _PERMISSION_RANK[needed]:
            missing.append(f"{scope}:{needed}")
    return missing


def validate_repo_full_name(repo: str) -> str:
    cleaned = repo.strip()
    if not _REPO_NAME_RE.match(cleaned) or ".." in cleaned:
        raise GitHubValidationError(
            "repository_full_name must be in 'owner/repo' format"
        )
    owner, name = cleaned.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."} or name.endswith(".git"):
        raise GitHubValidationError(
            "repository_full_name must be in 'owner/repo' format"
        )
    return cleaned


def split_repo_full_name(repo: str) -> Tuple[str, str]:
    validated = validate_repo_full_name(repo)
    owner, name = validated.split("/", 1)
    return owner, name


def normalize_relative_dir(path: str, *, field_name: str = "directory") -> str:
    cleaned = path.strip()
    if cleaned == "" or cleaned == ".":
        return ""
    if cleaned.startswith("/") or "\\" in cleaned or "\x00" in cleaned:
        raise GitHubValidationError(f"{field_name} must be a relative POSIX path")
    parts = [part for part in cleaned.split("/") if part != ""]
    if any(part in {".", "..", ".git"} or not _SAFE_DIR_SEGMENT_RE.match(part) for part in parts):
        raise GitHubValidationError(f"{field_name} contains an invalid path segment")
    normalized = "/".join(parts)
    if len(normalized) > 200:
        raise GitHubValidationError(f"{field_name} exceeds maximum length")
    return normalized


def validate_branch_name(branch: str, *, field_name: str = "branch") -> str:
    cleaned = branch.strip()
    if (
        not cleaned
        or len(cleaned) > 200
        or not _BRANCH_RE.match(cleaned)
        or ".." in cleaned
        or "//" in cleaned
        or "@{" in cleaned
        or cleaned.startswith("/")
        or cleaned.endswith("/")
        or cleaned.startswith(".")
        or cleaned.endswith(".")
        or cleaned.endswith(".lock")
        or "/." in cleaned
    ):
        raise GitHubValidationError(f"{field_name} is not a valid Git branch name")
    return cleaned


def _validate_template_placeholders(template: str, *, field_name: str) -> None:
    if "\x00" in template or "\n" in template or "\r" in template:
        raise GitHubValidationError(f"{field_name} contains invalid control characters")
    stripped = _PLACEHOLDER_RE.sub("", template)
    if "{" in stripped or "}" in stripped:
        raise GitHubValidationError(f"{field_name} has malformed or unsupported template braces")
    for match in _PLACEHOLDER_RE.finditer(template):
        key = match.group(1)
        if key not in _ALLOWED_PLACEHOLDERS:
            raise GitHubValidationError(
                f"{field_name} references unsupported placeholder '{{{key}}}'"
            )


def sanitize_slug_component(value: Optional[str], *, fallback: str = "unknown") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", (value or "").strip()).strip("._-")
    return cleaned or fallback


def build_template_context(
    *,
    run_id: str,
    slug: str,
    failure_class: Optional[str],
    project_id: str,
) -> Dict[str, str]:
    safe_run = re.sub(r"[^A-Za-z0-9_.-]+", "_", run_id).strip("._-") or "run"
    safe_fc = re.sub(r"[^A-Za-z0-9_-]+", "_", (failure_class or "failure")).strip("_-") or "failure"
    safe_proj = re.sub(r"[^A-Za-z0-9_-]+", "_", project_id).strip("_-") or "project"
    return {
        "run_id": safe_run,
        "slug": slug,
        "short_run_id": slug[:12] or "run",
        "failure_class": safe_fc,
        "project_id": safe_proj,
    }


def render_template(template: str, context: Dict[str, str]) -> str:
    return _PLACEHOLDER_RE.sub(lambda m: context[m.group(1)], template)


def validate_filename_template(template: str, *, kind: str) -> str:
    cleaned = template.strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned:
        raise GitHubValidationError(f"{kind}_filename_template must be a filename, not a path")
    _validate_template_placeholders(cleaned, field_name=f"{kind}_filename_template")
    sample = render_template(
        cleaned,
        build_template_context(
            run_id="run_sample_1",
            slug="run_sample_1",
            failure_class="tool_execution_error",
            project_id="proj_sample",
        ),
    )
    if kind in {"test", "fixture"}:
        if not _PY_FILENAME_RE.match(sample):
            raise GitHubValidationError(
                f"{kind}_filename_template must render to a valid Python filename ending in .py"
            )
    elif kind == "spec":
        if not _JSON_FILENAME_RE.match(sample) or ".." in sample:
            raise GitHubValidationError(
                "spec_filename_template must render to a valid filename ending in .json"
            )
    return cleaned


def validate_branch_template(template: str) -> str:
    cleaned = template.strip()
    _validate_template_placeholders(cleaned, field_name="branch_name_template")
    sample = render_template(
        cleaned,
        build_template_context(
            run_id="run_sample_1",
            slug="run_sample_1",
            failure_class="tool_execution_error",
            project_id="proj_sample",
        ),
    )
    validate_branch_name(sample, field_name="branch_name_template")
    return cleaned


def validate_pr_title_template(template: str) -> str:
    cleaned = template.strip()
    if not cleaned or len(cleaned) > 256:
        raise GitHubValidationError("pr_title_template must be between 1 and 256 characters")
    _validate_template_placeholders(cleaned, field_name="pr_title_template")
    return cleaned


def join_repo_path(directory: str, filename: str) -> str:
    return f"{directory}/{filename}" if directory else filename


def _is_secondary_rate_limit(resp: httpx.Response) -> bool:
    if resp.status_code != 403:
        return False
    if "retry-after" in resp.headers:
        return True
    if resp.headers.get("x-ratelimit-remaining") == "0":
        return True
    return False


def _retry_delay_seconds(resp: Optional[httpx.Response], attempt: int) -> float:
    if resp is not None:
        raw = resp.headers.get("retry-after")
        if raw and raw.isdigit():
            return float(min(int(raw), 10))
    return min(0.5 * (2 ** attempt), 4.0)


def _extract_github_message(resp: httpx.Response) -> str:
    try:
        payload = resp.json()
        if isinstance(payload, dict) and payload.get("message"):
            return redact_secrets(str(payload["message"]))
    except Exception:
        pass
    return redact_secrets(resp.text[:300] or f"HTTP {resp.status_code}")


class GitHubAppClient:
    def __init__(
        self,
        settings: Settings,
        *,
        client: Optional[httpx.AsyncClient] = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_retries: int = 2,
    ) -> None:
        self._settings = settings
        self._base_url = settings.github_api_base_url.rstrip("/")
        parsed_base = urlparse(self._base_url)
        if (
            parsed_base.scheme.lower() not in {"http", "https"}
            or not parsed_base.netloc
            or parsed_base.username is not None
            or parsed_base.password is not None
            or parsed_base.query
            or parsed_base.fragment
        ):
            raise GitHubConfigError("Invalid AGENTREPLAY_INGEST_GITHUB_API_BASE_URL")
        self._parsed_base = parsed_base
        self._external_client = client
        self._sleep = sleep_fn
        self._max_retries = max_retries

    def _resolve_trusted_url(
        self,
        url: str,
        *,
        token: Optional[str],
        extra_headers: Optional[Dict[str, str]],
        allow_oauth_exchange: bool,
    ) -> str:
        if allow_oauth_exchange:
            if url != GITHUB_OAUTH_ACCESS_TOKEN_URL:
                raise GitHubValidationError(
                    "Refusing OAuth token exchange against untrusted URL"
                )
            has_auth_header = token is not None or any(
                k.lower() == "authorization" for k in (extra_headers or {})
            )
            if has_auth_header:
                raise GitHubValidationError(
                    "Refusing to forward Bearer authorization to OAuth exchange endpoint"
                )
            return GITHUB_OAUTH_ACCESS_TOKEN_URL

        if url.startswith("//"):
            raise GitHubValidationError("Refusing to send GitHub API request to untrusted URL")

        parsed = urlparse(url)
        if parsed.scheme or parsed.netloc:
            base_path = self._parsed_base.path.rstrip("/")
            same_path_prefix = not base_path or parsed.path == base_path or parsed.path.startswith(f"{base_path}/")
            if (
                parsed.username is not None
                or parsed.password is not None
                or parsed.scheme.lower() != self._parsed_base.scheme.lower()
                or parsed.netloc.lower() != self._parsed_base.netloc.lower()
                or not same_path_prefix
            ):
                raise GitHubValidationError(
                    "Refusing to send GitHub API request to untrusted URL"
                )
            return url

        if not url.startswith("/"):
            raise GitHubValidationError("GitHub API path must start with '/'")
        return f"{self._base_url}{url}"

    async def _request(
        self,
        method: str,
        url: str,
        *,
        token: Optional[str] = None,
        json_body: Any = None,
        params: Optional[Dict[str, Any]] = None,
        extra_headers: Optional[Dict[str, str]] = None,
        allow_oauth_exchange: bool = False,
    ) -> httpx.Response:
        full_url = self._resolve_trusted_url(
            url,
            token=token,
            extra_headers=extra_headers,
            allow_oauth_exchange=allow_oauth_exchange,
        )
        headers: Dict[str, str] = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "AgentReplay/1.0",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if extra_headers:
            headers.update(extra_headers)

        async def _send(http: httpx.AsyncClient) -> httpx.Response:
            last_exc: Optional[Exception] = None
            for attempt in range(self._max_retries + 1):
                try:
                    resp = await http.request(
                        method,
                        full_url,
                        headers=headers,
                        json=json_body,
                        params=params,
                    )
                except httpx.RequestError as exc:
                    last_exc = exc
                    if attempt < self._max_retries:
                        await self._sleep(_retry_delay_seconds(None, attempt))
                        continue
                    raise GitHubAPIError(
                        502, f"GitHub API network error: {redact_secrets(str(exc))}"
                    ) from exc

                if resp.status_code in _RETRYABLE_STATUS_CODES or _is_secondary_rate_limit(resp):
                    if attempt < self._max_retries:
                        await self._sleep(_retry_delay_seconds(resp, attempt))
                        continue
                    retry_after = resp.headers.get("retry-after")
                    raise GitHubRateLimitError(
                        f"GitHub API rate limit or temporary error ({resp.status_code}): {_extract_github_message(resp)}",
                        retry_after=int(retry_after) if retry_after and retry_after.isdigit() else None,
                    )
                return resp
            raise GitHubAPIError(502, f"GitHub API request failed: {last_exc}")

        if self._external_client is not None:
            return await _send(self._external_client)
        async with httpx.AsyncClient(timeout=20.0) as http:
            return await _send(http)

    def _app_jwt(self) -> str:
        if not self._settings.github_app_id or not self._settings.github_app_private_key:
            raise GitHubConfigError(
                "AGENTREPLAY_INGEST_GITHUB_APP_ID and AGENTREPLAY_INGEST_GITHUB_APP_PRIVATE_KEY must be set"
            )
        return build_app_jwt(
            self._settings.github_app_id,
            self._settings.github_app_private_key,
        )

    def _raise_for_status(self, resp: httpx.Response, *, context: str) -> None:
        if 200 <= resp.status_code < 300:
            return
        msg = _extract_github_message(resp)
        if resp.status_code == 401:
            raise GitHubAuthError(f"{context}: {msg}")
        if resp.status_code == 403:
            raise GitHubPermissionError(f"{context}: {msg}")
        if resp.status_code == 404:
            raise GitHubNotFoundError(f"{context}: {msg}")
        if resp.status_code in {409, 422}:
            raise GitHubConflictError(f"{context}: {msg}")
        raise GitHubAPIError(resp.status_code, f"{context}: {msg}")

    async def get_installation(self, installation_id: int) -> Dict[str, Any]:
        resp = await self._request(
            "GET",
            f"/app/installations/{installation_id}",
            token=self._app_jwt(),
        )
        self._raise_for_status(resp, context="GitHub installation lookup failed")
        return resp.json()

    async def delete_installation(self, installation_id: int) -> None:
        resp = await self._request(
            "DELETE",
            f"/app/installations/{installation_id}",
            token=self._app_jwt(),
        )
        if resp.status_code == 404:
            return
        self._raise_for_status(resp, context="GitHub installation deletion failed")

    async def create_installation_token(
        self,
        installation_id: int,
        *,
        repositories: Optional[List[str]] = None,
        permissions: Optional[Dict[str, str]] = None,
    ) -> str:
        body: Dict[str, Any] = {}
        if repositories:
            body["repositories"] = repositories
        if permissions:
            body["permissions"] = permissions
        resp = await self._request(
            "POST",
            f"/app/installations/{installation_id}/access_tokens",
            token=self._app_jwt(),
            json_body=body or None,
        )
        self._raise_for_status(resp, context="Failed to mint GitHub installation token")
        data = resp.json()
        token = data.get("token")
        if not token:
            raise GitHubAuthError("GitHub installation token response did not contain a token")
        return str(token)

    async def list_installation_repositories(self, token: str) -> List[Dict[str, Any]]:
        repos: List[Dict[str, Any]] = []
        page = 1
        while True:
            resp = await self._request(
                "GET",
                "/installation/repositories",
                token=token,
                params={"per_page": 100, "page": page},
            )
            self._raise_for_status(resp, context="Failed to list installation repositories")
            data = resp.json()
            batch = data.get("repositories") or []
            repos.extend(batch)
            total_count = int(data.get("total_count") or len(repos))
            if len(batch) < 100 or len(repos) >= total_count:
                break
            page += 1
        return repos

    async def verify_user_has_installation(self, *, code: str, installation_id: int) -> bool:
        if not self._settings.github_app_client_id or not self._settings.github_app_client_secret:
            raise GitHubConfigError(
                "AGENTREPLAY_INGEST_GITHUB_APP_CLIENT_ID and AGENTREPLAY_INGEST_GITHUB_APP_CLIENT_SECRET must be configured"
            )
        if not code or not code.strip():
            raise GitHubAuthError("Missing GitHub OAuth authorization code")
        resp = await self._request(
            "POST",
            GITHUB_OAUTH_ACCESS_TOKEN_URL,
            json_body={
                "client_id": self._settings.github_app_client_id,
                "client_secret": self._settings.github_app_client_secret,
                "code": code.strip(),
            },
            extra_headers={"Accept": "application/json"},
            allow_oauth_exchange=True,
        )
        if resp.status_code != 200:
            raise GitHubAuthError("Failed to exchange GitHub OAuth code")
        user_token = resp.json().get("access_token")
        if not user_token:
            raise GitHubAuthError("GitHub OAuth code exchange returned no access token")
        page = 1
        while True:
            inst_resp = await self._request(
                "GET",
                "/user/installations",
                token=user_token,
                params={"per_page": 100, "page": page},
            )
            self._raise_for_status(inst_resp, context="Failed to verify user GitHub installations")
            payload = inst_resp.json()
            items = payload.get("installations") or []
            if any(int(item.get("id", -1)) == int(installation_id) for item in items):
                return True
            if len(items) < 100:
                return False
            page += 1

    async def get_repository(self, token: str, owner: str, repo: str) -> Dict[str, Any]:
        resp = await self._request("GET", f"/repos/{owner}/{repo}", token=token)
        self._raise_for_status(resp, context=f"Failed to read repository {owner}/{repo}")
        return resp.json()

    async def get_ref(
        self, token: str, owner: str, repo: str, branch: str
    ) -> Optional[Dict[str, Any]]:
        encoded = quote(branch, safe="/")
        resp = await self._request(
            "GET", f"/repos/{owner}/{repo}/git/ref/heads/{encoded}", token=token
        )
        if resp.status_code == 404:
            return None
        self._raise_for_status(resp, context=f"Failed to read branch '{branch}'")
        return resp.json()

    async def create_ref(
        self, token: str, owner: str, repo: str, branch: str, sha: str
    ) -> Dict[str, Any]:
        resp = await self._request(
            "POST",
            f"/repos/{owner}/{repo}/git/refs",
            token=token,
            json_body={"ref": f"refs/heads/{branch}", "sha": sha},
        )
        self._raise_for_status(resp, context=f"Failed to create branch '{branch}'")
        return resp.json()

    async def update_ref(
        self,
        token: str,
        owner: str,
        repo: str,
        branch: str,
        sha: str,
        *,
        force: bool = False,
    ) -> Dict[str, Any]:
        encoded = quote(branch, safe="/")
        resp = await self._request(
            "PATCH",
            f"/repos/{owner}/{repo}/git/refs/heads/{encoded}",
            token=token,
            json_body={"sha": sha, "force": force},
        )
        self._raise_for_status(resp, context=f"Failed to update branch '{branch}'")
        return resp.json()

    async def get_commit(
        self, token: str, owner: str, repo: str, commit_sha: str
    ) -> Dict[str, Any]:
        resp = await self._request(
            "GET", f"/repos/{owner}/{repo}/git/commits/{commit_sha}", token=token
        )
        self._raise_for_status(resp, context="Failed to fetch Git commit")
        return resp.json()

    async def get_tree(
        self, token: str, owner: str, repo: str, tree_sha: str, *, recursive: bool = True
    ) -> Dict[str, Any]:
        params = {"recursive": "1"} if recursive else None
        resp = await self._request(
            "GET",
            f"/repos/{owner}/{repo}/git/trees/{tree_sha}",
            token=token,
            params=params,
        )
        self._raise_for_status(resp, context="Failed to fetch Git tree")
        return resp.json()

    async def file_exists_on_ref(
        self, token: str, owner: str, repo: str, path: str, ref: str
    ) -> bool:
        encoded_path = quote(path, safe="/")
        resp = await self._request(
            "GET",
            f"/repos/{owner}/{repo}/contents/{encoded_path}",
            token=token,
            params={"ref": ref},
        )
        if resp.status_code == 404:
            return False
        self._raise_for_status(resp, context=f"Failed to inspect path '{path}'")
        return True

    async def create_blob(self, token: str, owner: str, repo: str, content: str) -> str:
        encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
        resp = await self._request(
            "POST",
            f"/repos/{owner}/{repo}/git/blobs",
            token=token,
            json_body={"content": encoded, "encoding": "base64"},
        )
        self._raise_for_status(resp, context="Failed to create Git blob")
        return str(resp.json()["sha"])

    async def create_tree(
        self, token: str, owner: str, repo: str, base_tree_sha: str, entries: List[Dict[str, Any]]
    ) -> str:
        resp = await self._request(
            "POST",
            f"/repos/{owner}/{repo}/git/trees",
            token=token,
            json_body={"base_tree": base_tree_sha, "tree": entries},
        )
        self._raise_for_status(resp, context="Failed to create Git tree")
        return str(resp.json()["sha"])

    async def create_commit(
        self,
        token: str,
        owner: str,
        repo: str,
        *,
        message: str,
        tree_sha: str,
        parent_shas: List[str],
    ) -> str:
        resp = await self._request(
            "POST",
            f"/repos/{owner}/{repo}/git/commits",
            token=token,
            json_body={"message": message, "tree": tree_sha, "parents": parent_shas},
        )
        self._raise_for_status(resp, context="Failed to create Git commit")
        return str(resp.json()["sha"])

    async def list_open_pulls_for_head(
        self, token: str, owner: str, repo: str, *, head_owner: str, branch: str
    ) -> List[Dict[str, Any]]:
        resp = await self._request(
            "GET",
            f"/repos/{owner}/{repo}/pulls",
            token=token,
            params={"state": "open", "head": f"{head_owner}:{branch}", "per_page": 20},
        )
        self._raise_for_status(resp, context="Failed to query open pull requests")
        return list(resp.json())

    async def get_pull(self, token: str, owner: str, repo: str, pr_number: int) -> Dict[str, Any]:
        resp = await self._request(
            "GET", f"/repos/{owner}/{repo}/pulls/{pr_number}", token=token
        )
        self._raise_for_status(resp, context=f"Failed to fetch pull request #{pr_number}")
        return resp.json()

    async def create_pull(
        self,
        token: str,
        owner: str,
        repo: str,
        *,
        title: str,
        body: str,
        head: str,
        base: str,
    ) -> Dict[str, Any]:
        resp = await self._request(
            "POST",
            f"/repos/{owner}/{repo}/pulls",
            token=token,
            json_body={"title": title, "body": body, "head": head, "base": base},
        )
        self._raise_for_status(resp, context="Failed to create pull request")
        return resp.json()

    async def update_pull(
        self,
        token: str,
        owner: str,
        repo: str,
        pr_number: int,
        *,
        title: str,
        body: str,
    ) -> Dict[str, Any]:
        resp = await self._request(
            "PATCH",
            f"/repos/{owner}/{repo}/pulls/{pr_number}",
            token=token,
            json_body={"title": title, "body": body},
        )
        self._raise_for_status(resp, context=f"Failed to update pull request #{pr_number}")
        return resp.json()
