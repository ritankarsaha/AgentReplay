from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import hmac
import json
import re
import subprocess
import sys
import textwrap
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from sqlalchemy import select

import app.github_app as github_app_mod
import app.routers.runs as runs_router
from app.assertion_spec import AssertionSpec
from app.config import Settings
from app.db import get_db
from app.github_app import (
    GITHUB_OAUTH_ACCESS_TOKEN_URL,
    GitHubAppClient,
    GitHubConfigError,
    GitHubValidationError,
    build_app_jwt,
    verify_install_state,
)
from app.main import app
from app.models import (
    GeneratedTestPR,
    GitHubAuditLog,
    GitHubInstallation,
    Run,
    SpanModel,
)

from .conftest import (
    OTHER_API_KEY,
    OTHER_PROJECT_ID,
    OWNER_EMAIL,
    TEST_PROJECT_ID,
    auth_headers,
    viewer_headers,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _generate_rsa_pem() -> tuple[str, rsa.RSAPublicKey]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    return pem, private_key.public_key()


TEST_PEM, TEST_PUB_KEY = _generate_rsa_pem()
TEST_APP_ID = "98765"
TEST_APP_SLUG = "agentreplay-test-app"
TEST_WEBHOOK_SECRET = "whsec_test_secret_123"
TEST_STATE_SECRET = "state_secret_test_123"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _git_blob_sha(content: str) -> str:
    raw = content.encode("utf-8")
    return hashlib.sha1(f"blob {len(raw)}\0".encode("ascii") + raw).hexdigest()


class FakeGitHubServer:
    def __init__(self) -> None:
        self.installations: Dict[int, Dict[str, Any]] = {
            1001: {
                "id": 1001,
                "account": {"login": "acme", "type": "Organization"},
                "repository_selection": "selected",
                "permissions": {"contents": "write", "pull_requests": "write", "metadata": "read"},
                "suspended_at": None,
                "repos": [
                    {"id": 1, "full_name": "acme/agent-repo", "default_branch": "main", "private": True},
                    {"id": 2, "full_name": "acme/pkg-repo", "default_branch": "develop", "private": False},
                ],
            }
        }
        self.repos: Dict[str, Dict[str, Any]] = {}
        self.token_requests: List[Dict[str, Any]] = []
        self.token_counter = 0
        self.valid_tokens: Dict[str, Dict[str, Any]] = {}
        self.deleted_installations: List[int] = []
        self.transient_failures: List[tuple[str, str, int, Optional[str]]] = []
        self.init_repo("acme/agent-repo", default_branch="main", initial_files={"README.md": "# Agent\n"})
        self.init_repo(
            "acme/pkg-repo",
            default_branch="develop",
            initial_files={"tests/agentreplay/__init__.py": ""},
        )
        self.pull_counter = 0
        self.commit_counter = 0
        self.tree_counter = 0
        self.oauth_user_installations: Dict[str, List[int]] = {"valid_code": [1001], "other_user_code": [9999]}
        self.request_log: List[tuple[str, str]] = []
        self.oauth_exchange_headers: List[Dict[str, str]] = []

    def init_repo(
        self,
        full_name: str,
        *,
        default_branch: str = "main",
        initial_files: Optional[Dict[str, str]] = None,
    ) -> None:
        blobs: Dict[str, str] = {}
        tree_files: Dict[str, str] = {}
        for path, content in (initial_files or {}).items():
            sha = _git_blob_sha(content)
            blobs[sha] = content
            tree_files[path] = sha
        tree_sha = f"tree_init_{len(self.repos) + 1}"
        commit_sha = f"commit_init_{len(self.repos) + 1}"
        self.repos[full_name] = {
            "default_branch": default_branch,
            "refs": {default_branch: commit_sha},
            "commits": {commit_sha: {"sha": commit_sha, "tree": {"sha": tree_sha}, "parents": []}},
            "trees": {tree_sha: tree_files},
            "blobs": blobs,
            "pulls": [],
        }

    def get_branch_files(self, full_name: str, branch: str) -> Dict[str, str]:
        repo = self.repos[full_name]
        commit_sha = repo["refs"][branch]
        tree_sha = repo["commits"][commit_sha]["tree"]["sha"]
        return {path: repo["blobs"][sha] for path, sha in repo["trees"][tree_sha].items()}

    def _verify_app_jwt(self, auth_header: str) -> None:
        assert auth_header.startswith("Bearer ")
        token = auth_header[7:]
        parts = token.split(".")
        assert len(parts) == 3
        signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
        sig_padded = parts[2] + "=" * (-len(parts[2]) % 4)
        sig = base64.urlsafe_b64decode(sig_padded)
        TEST_PUB_KEY.verify(sig, signing_input, padding.PKCS1v15(), hashes.SHA256())
        payload = json.loads(
            base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)).decode("utf-8")
        )
        assert payload["iss"] == TEST_APP_ID

    def _check_token(self, auth_header: str, *, repo_name: Optional[str] = None, needed: Optional[str] = None) -> Dict[str, Any]:
        assert auth_header.startswith("Bearer ")
        tok = auth_header[7:]
        info = self.valid_tokens.get(tok)
        assert info is not None, f"Invalid installation token: {tok}"
        if repo_name and info.get("repositories"):
            assert repo_name in info["repositories"]
        if needed and info.get("permissions"):
            assert info["permissions"].get(needed) == "write"
        return info

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        self.request_log.append((method, path))

        for idx, (f_method, f_pattern, status_code, retry_after) in enumerate(self.transient_failures):
            if f_method == method and re.search(f_pattern, path):
                self.transient_failures.pop(idx)
                headers = {"Retry-After": retry_after} if retry_after else {}
                return httpx.Response(status_code, json={"message": "temporary upstream error"}, headers=headers)

        if str(request.url).startswith("https://github.com/login/oauth/access_token"):
            self.oauth_exchange_headers.append({k.lower(): v for k, v in request.headers.items()})
            body = json.loads(request.content.decode("utf-8"))
            code = body.get("code")
            if code not in self.oauth_user_installations:
                return httpx.Response(401, json={"error": "bad_verification_code"})
            return httpx.Response(200, json={"access_token": f"ghu_{code}"})

        if path == "/user/installations" and method == "GET":
            tok = request.headers.get("Authorization", "")[7:]
            code = tok.removeprefix("ghu_")
            ids = self.oauth_user_installations.get(code, [])
            return httpx.Response(200, json={"installations": [{"id": i} for i in ids]})

        auth = request.headers.get("Authorization", "")

        m = re.fullmatch(r"/app/installations/(\d+)", path)
        if m:
            self._verify_app_jwt(auth)
            inst_id = int(m.group(1))
            inst = self.installations.get(inst_id)
            if inst is None:
                return httpx.Response(404, json={"message": "Not Found"})
            if method == "GET":
                return httpx.Response(200, json={k: v for k, v in inst.items() if k != "repos"})
            if method == "DELETE":
                self.deleted_installations.append(inst_id)
                self.installations.pop(inst_id, None)
                return httpx.Response(204)

        m = re.fullmatch(r"/app/installations/(\d+)/access_tokens", path)
        if m and method == "POST":
            self._verify_app_jwt(auth)
            inst_id = int(m.group(1))
            if inst_id not in self.installations:
                return httpx.Response(404, json={"message": "Not Found"})
            body = json.loads(request.content.decode("utf-8")) if request.content else {}
            self.token_counter += 1
            tok = f"ghs_test_secret_token_{self.token_counter}"
            self.token_requests.append({"installation_id": inst_id, **body})
            self.valid_tokens[tok] = {"installation_id": inst_id, **body}
            return httpx.Response(201, json={"token": tok, "expires_at": "2027-01-01T00:00:00Z"})

        if path == "/installation/repositories" and method == "GET":
            info = self._check_token(auth)
            inst = self.installations[info["installation_id"]]
            repos = inst["repos"]
            page = int(request.url.params.get("page", "1"))
            per_page = int(request.url.params.get("per_page", "100"))
            start = (page - 1) * per_page
            return httpx.Response(
                200,
                json={"total_count": len(repos), "repositories": repos[start : start + per_page]},
            )

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)", path)
        if m and method == "GET":
            full_name = f"{m.group(1)}/{m.group(2)}"
            self._check_token(auth, repo_name=m.group(2))
            repo = self.repos.get(full_name)
            if not repo:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(
                200,
                json={"full_name": full_name, "default_branch": repo["default_branch"]},
            )

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/contents/(.+)", path)
        if m and method == "GET":
            full_name = f"{m.group(1)}/{m.group(2)}"
            file_path = unquote(m.group(3))
            ref = request.url.params.get("ref") or self.repos[full_name]["default_branch"]
            self._check_token(auth, repo_name=m.group(2))
            files = self.get_branch_files(full_name, ref)
            if file_path not in files:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"path": file_path, "type": "file"})

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/git/refs?/heads/(.+)", path)
        if m:
            full_name = f"{m.group(1)}/{m.group(2)}"
            branch = unquote(m.group(3))
            self._check_token(auth, repo_name=m.group(2))
            repo = self.repos[full_name]
            if method == "GET":
                sha = repo["refs"].get(branch)
                if not sha:
                    return httpx.Response(404, json={"message": "Not Found"})
                return httpx.Response(200, json={"ref": f"refs/heads/{branch}", "object": {"sha": sha}})
            if method == "PATCH":
                if branch not in repo["refs"]:
                    return httpx.Response(404, json={"message": "Not Found"})
                body = json.loads(request.content.decode("utf-8"))
                repo["refs"][branch] = body["sha"]
                return httpx.Response(200, json={"ref": f"refs/heads/{branch}", "object": {"sha": body["sha"]}})

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/git/refs", path)
        if m and method == "POST":
            full_name = f"{m.group(1)}/{m.group(2)}"
            self._check_token(auth, repo_name=m.group(2), needed="contents")
            repo = self.repos[full_name]
            body = json.loads(request.content.decode("utf-8"))
            branch = body["ref"].removeprefix("refs/heads/")
            if branch in repo["refs"]:
                return httpx.Response(422, json={"message": "Reference already exists"})
            repo["refs"][branch] = body["sha"]
            return httpx.Response(201, json={"ref": body["ref"], "object": {"sha": body["sha"]}})

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/git/commits/([^/]+)", path)
        if m and method == "GET":
            full_name = f"{m.group(1)}/{m.group(2)}"
            self._check_token(auth, repo_name=m.group(2))
            commit = self.repos[full_name]["commits"].get(m.group(3))
            if not commit:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json=commit)

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/git/commits", path)
        if m and method == "POST":
            full_name = f"{m.group(1)}/{m.group(2)}"
            self._check_token(auth, repo_name=m.group(2), needed="contents")
            body = json.loads(request.content.decode("utf-8"))
            self.commit_counter += 1
            sha = f"commit_{self.commit_counter}"
            self.repos[full_name]["commits"][sha] = {
                "sha": sha,
                "message": body["message"],
                "tree": {"sha": body["tree"]},
                "parents": body["parents"],
            }
            return httpx.Response(201, json={"sha": sha})

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/git/trees/([^/]+)", path)
        if m and method == "GET":
            full_name = f"{m.group(1)}/{m.group(2)}"
            self._check_token(auth, repo_name=m.group(2))
            files = self.repos[full_name]["trees"].get(m.group(3))
            if files is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(
                200,
                json={
                    "sha": m.group(3),
                    "tree": [{"path": p, "type": "blob", "sha": s} for p, s in files.items()],
                },
            )

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/git/trees", path)
        if m and method == "POST":
            full_name = f"{m.group(1)}/{m.group(2)}"
            self._check_token(auth, repo_name=m.group(2), needed="contents")
            body = json.loads(request.content.decode("utf-8"))
            repo = self.repos[full_name]
            new_files = dict(repo["trees"][body["base_tree"]])
            for entry in body["tree"]:
                new_files[entry["path"]] = entry["sha"]
            self.tree_counter += 1
            sha = f"tree_{self.tree_counter}"
            repo["trees"][sha] = new_files
            return httpx.Response(201, json={"sha": sha})

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/git/blobs", path)
        if m and method == "POST":
            full_name = f"{m.group(1)}/{m.group(2)}"
            self._check_token(auth, repo_name=m.group(2), needed="contents")
            body = json.loads(request.content.decode("utf-8"))
            content = base64.b64decode(body["content"]).decode("utf-8")
            sha = _git_blob_sha(content)
            self.repos[full_name]["blobs"][sha] = content
            return httpx.Response(201, json={"sha": sha})

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/pulls", path)
        if m:
            full_name = f"{m.group(1)}/{m.group(2)}"
            repo = self.repos[full_name]
            if method == "GET":
                self._check_token(auth, repo_name=m.group(2))
                head = request.url.params.get("head")
                state = request.url.params.get("state", "open")
                matches = [
                    p
                    for p in repo["pulls"]
                    if (state == "all" or p["state"] == state)
                    and (head is None or f"{m.group(1)}:{p['head']['ref']}" == head)
                ]
                return httpx.Response(200, json=matches)
            if method == "POST":
                self._check_token(auth, repo_name=m.group(2), needed="pull_requests")
                body = json.loads(request.content.decode("utf-8"))
                for existing in repo["pulls"]:
                    if existing["state"] == "open" and existing["head"]["ref"] == body["head"]:
                        return httpx.Response(422, json={"message": "A pull request already exists"})
                self.pull_counter += 1
                num = self.pull_counter
                pr = {
                    "number": num,
                    "html_url": f"https://github.com/{full_name}/pull/{num}",
                    "state": "open",
                    "merged": False,
                    "title": body["title"],
                    "body": body["body"],
                    "head": {"ref": body["head"]},
                    "base": {"ref": body["base"]},
                }
                repo["pulls"].append(pr)
                return httpx.Response(201, json=pr)

        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/pulls/(\d+)", path)
        if m:
            full_name = f"{m.group(1)}/{m.group(2)}"
            num = int(m.group(3))
            repo = self.repos[full_name]
            pr = next((p for p in repo["pulls"] if p["number"] == num), None)
            if pr is None:
                return httpx.Response(404, json={"message": "Not Found"})
            if method == "GET":
                self._check_token(auth, repo_name=m.group(2))
                return httpx.Response(200, json=pr)
            if method == "PATCH":
                self._check_token(auth, repo_name=m.group(2), needed="pull_requests")
                body = json.loads(request.content.decode("utf-8"))
                if "title" in body:
                    pr["title"] = body["title"]
                if "body" in body:
                    pr["body"] = body["body"]
                return httpx.Response(200, json=pr)

        return httpx.Response(404, json={"message": f"Unhandled fake GitHub route: {method} {path}"})


@pytest.fixture
def fake_github(monkeypatch):
    server = FakeGitHubServer()
    monkeypatch.setenv("AGENTREPLAY_INGEST_GITHUB_APP_ID", TEST_APP_ID)
    monkeypatch.setenv("AGENTREPLAY_INGEST_GITHUB_APP_SLUG", TEST_APP_SLUG)
    monkeypatch.setenv("AGENTREPLAY_INGEST_GITHUB_APP_PRIVATE_KEY", TEST_PEM)
    monkeypatch.setenv("AGENTREPLAY_INGEST_GITHUB_APP_CLIENT_ID", "cid_test")
    monkeypatch.setenv("AGENTREPLAY_INGEST_GITHUB_APP_CLIENT_SECRET", "csec_test")
    monkeypatch.setenv("AGENTREPLAY_INGEST_GITHUB_APP_WEBHOOK_SECRET", TEST_WEBHOOK_SECRET)
    monkeypatch.setenv("AGENTREPLAY_INGEST_GITHUB_STATE_SECRET", TEST_STATE_SECRET)
    monkeypatch.setenv("AGENTREPLAY_INGEST_VIEWER_PUBLIC_URL", "https://app.agentreplay.test")

    transport = httpx.MockTransport(server.handler)
    async_client = httpx.AsyncClient(transport=transport, base_url="https://api.github.com")

    orig_init = GitHubAppClient.__init__

    async def _noop_sleep(_seconds: float) -> None:
        return None

    def _patched_init(self, settings: Settings, **kwargs):
        kwargs.setdefault("client", async_client)
        kwargs.setdefault("sleep_fn", _noop_sleep)
        orig_init(self, settings, **kwargs)

    monkeypatch.setattr(GitHubAppClient, "__init__", _patched_init)
    return server


async def _seed_classified_failure_run(
    run_id: str = "run-fail-1",
    *,
    project_id: str = TEST_PROJECT_ID,
    status: str = "failure",
    classification_status: str = "done",
    assertion_spec: Optional[dict] = None,
) -> None:
    override = app.dependency_overrides[get_db]
    tool_span_id = f"{run_id}-tool-1"
    diagnosis: Optional[dict] = None
    if classification_status == "done":
        diagnosis = {
            "failure_class": "tool_execution_error",
            "culprit_span_id": tool_span_id,
            "text": "Agent omitted the required lookup_order tool call and returned a guess.",
            "suggested_assertion": {
                "type": "structural",
                "description": "Assert lookup_order is called at least once.",
            },
        }
        if assertion_spec is not None:
            diagnosis["assertion_spec"] = assertion_spec

    async for db in override():
        run = Run(
            id=run_id,
            project_id=project_id,
            agent_version="v1.2.3",
            framework="langgraph",
            started_at=_now(),
            last_seen_at=_now(),
            status=status,
            failure_class="tool_execution_error" if classification_status == "done" else None,
            root_span_id=tool_span_id if classification_status == "done" else None,
            classification_status=classification_status,
            diagnosis=diagnosis,
        )
        db.add(run)
        db.add(
            SpanModel(
                id=f"{run_id}-root",
                run_id=run_id,
                parent_id=None,
                type="checkpoint",
                name="entrypoint_input",
                input={"order_id": "A1"},
                output=None,
                error=None,
                started_at=_now(),
                duration_ms=0.0,
                fingerprint="fp-root",
            )
        )
        db.add(
            SpanModel(
                id=f"{run_id}-tool-1",
                run_id=run_id,
                parent_id=f"{run_id}-root",
                type="tool",
                name="lookup_order",
                input={"args": ["A1"], "kwargs": {}},
                output={"status": "shipped"},
                error=None,
                started_at=_now(),
                duration_ms=12.0,
                fingerprint="fp-tool-1",
            )
        )
        await db.commit()


async def _connect_and_configure(
    client: httpx.AsyncClient,
    *,
    repo: str = "acme/agent-repo",
    installation_id: int = 1001,
    config_overrides: Optional[dict] = None,
) -> None:
    install_resp = await client.post(
        "/v1/github/install-url", headers=viewer_headers(project_id=TEST_PROJECT_ID)
    )
    assert install_resp.status_code == 200
    state = parse_qs(urlparse(install_resp.json()["install_url"]).query)["state"][0]
    cb_resp = await client.post(
        "/v1/github/installations/callback",
        json={
            "installation_id": installation_id,
            "setup_action": "install",
            "state": state,
            "code": "valid_code",
        },
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert cb_resp.status_code == 200
    cfg_payload = {"repository_full_name": repo, **(config_overrides or {})}
    cfg_resp = await client.put(
        "/v1/github/config",
        json=cfg_payload,
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert cfg_resp.status_code == 200


# --- 1. GitHub App installation, state security & JWT ------------------------


def test_app_jwt_builds_valid_rs256_token_with_escaped_newlines():
    escaped_pem = TEST_PEM.replace("\n", "\\n")
    jwt_token = build_app_jwt(TEST_APP_ID, escaped_pem, now=1_800_000_000)
    header_b64, payload_b64, sig_b64 = jwt_token.split(".")
    sig = base64.urlsafe_b64decode(sig_b64 + "=" * (-len(sig_b64) % 4))
    TEST_PUB_KEY.verify(
        sig, f"{header_b64}.{payload_b64}".encode("ascii"), padding.PKCS1v15(), hashes.SHA256()
    )
    payload = json.loads(
        base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)).decode("utf-8")
    )
    assert payload["iss"] == TEST_APP_ID
    assert payload["exp"] - payload["iat"] == 600


async def test_install_flow_binds_state_and_prevents_replay_and_hijack(client, fake_github):
    url_resp = await client.post(
        "/v1/github/install-url", headers=viewer_headers(project_id=TEST_PROJECT_ID)
    )
    assert url_resp.status_code == 200
    install_url = url_resp.json()["install_url"]
    assert install_url.startswith(f"https://github.com/apps/{TEST_APP_SLUG}/installations/new?state=")
    state = parse_qs(urlparse(install_url).query)["state"][0]
    parsed_state = verify_install_state(state, TEST_STATE_SECRET)
    assert parsed_state["project_id"] == TEST_PROJECT_ID
    assert parsed_state["owner_email"] == OWNER_EMAIL

    # Different user / different project cannot hijack the state token
    hijack = await client.post(
        "/v1/github/installations/callback",
        json={
            "installation_id": 1001,
            "setup_action": "install",
            "state": state,
            "code": "valid_code",
        },
        headers=viewer_headers(email="other@example.com", project_id=OTHER_PROJECT_ID),
    )
    assert hijack.status_code == 401

    # Tampered state rejected
    tampered = state[:-4] + "AAAA"
    bad_sig = await client.post(
        "/v1/github/installations/callback",
        json={
            "installation_id": 1001,
            "setup_action": "install",
            "state": tampered,
            "code": "valid_code",
        },
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert bad_sig.status_code == 401

    # Legitimate callback succeeds
    ok = await client.post(
        "/v1/github/installations/callback",
        json={
            "installation_id": 1001,
            "setup_action": "install",
            "state": state,
            "code": "valid_code",
        },
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["installation_id"] == 1001
    assert body["account_login"] == "acme"
    assert body["has_required_permissions"] is True
    assert set(body["repositories"]) == {"acme/agent-repo", "acme/pkg-repo"}

    # Replaying the same single-use state fails
    replay = await client.post(
        "/v1/github/installations/callback",
        json={
            "installation_id": 1001,
            "setup_action": "install",
            "state": state,
            "code": "valid_code",
        },
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert replay.status_code == 401

    # API key callers cannot mint viewer install URLs
    api_key_attempt = await client.post("/v1/github/install-url", headers=auth_headers())
    assert api_key_attempt.status_code == 401


async def test_install_request_sets_pending_approval_and_blocks_operations(client, fake_github):
    url_resp = await client.post(
        "/v1/github/install-url", headers=viewer_headers(project_id=TEST_PROJECT_ID)
    )
    state = parse_qs(urlparse(url_resp.json()["install_url"]).query)["state"][0]
    cb = await client.post(
        "/v1/github/installations/callback",
        json={"installation_id": 1001, "setup_action": "request", "state": state},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert cb.status_code == 200
    assert cb.json()["status"] == "pending_approval"

    repos = await client.get("/v1/github/repositories", headers=auth_headers())
    assert repos.status_code == 403


async def test_oauth_user_verification_blocks_unauthorized_installation_id(
    client, fake_github, monkeypatch
):
    monkeypatch.setenv("AGENTREPLAY_INGEST_GITHUB_APP_CLIENT_ID", "cid_test")
    monkeypatch.setenv("AGENTREPLAY_INGEST_GITHUB_APP_CLIENT_SECRET", "csec_test")
    url_resp = await client.post(
        "/v1/github/install-url", headers=viewer_headers(project_id=TEST_PROJECT_ID)
    )
    state = parse_qs(urlparse(url_resp.json()["install_url"]).query)["state"][0]

    denied = await client.post(
        "/v1/github/installations/callback",
        json={
            "installation_id": 1001,
            "setup_action": "install",
            "state": state,
            "code": "other_user_code",
        },
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert denied.status_code == 403


# --- 2 & 3. Repository authorization, permissions & least-privilege ----------


async def test_unauthorized_repo_rejected_and_audited(client, fake_github):
    await _connect_and_configure(client, repo="acme/agent-repo")

    bad_cfg = await client.put(
        "/v1/github/config",
        json={"repository_full_name": "evil/ungranted-repo"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert bad_cfg.status_code == 403

    await _seed_classified_failure_run(
        "run-unauth-repo",
        assertion_spec={"must_call_tools": ["lookup_order"], "no_exception": True, "rationale": "x", "model": "m"},
    )
    bad_pr = await client.post(
        "/v1/runs/run-unauth-repo/open-pr",
        json={"entrypoint": "agent:run", "repository_full_name": "evil/ungranted-repo"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert bad_pr.status_code == 403

    audit_resp = await client.get("/v1/github/audit", headers=auth_headers())
    actions = [e["action"] for e in audit_resp.json()["events"]]
    assert "auth_denied" in actions


async def test_missing_permissions_rejected_with_403(client, fake_github):
    fake_github.installations[1001]["permissions"] = {"contents": "read", "pull_requests": "write"}
    url_resp = await client.post(
        "/v1/github/install-url", headers=viewer_headers(project_id=TEST_PROJECT_ID)
    )
    state = parse_qs(urlparse(url_resp.json()["install_url"]).query)["state"][0]
    cb = await client.post(
        "/v1/github/installations/callback",
        json={
            "installation_id": 1001,
            "setup_action": "install",
            "state": state,
            "code": "valid_code",
        },
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert cb.json()["has_required_permissions"] is False
    assert "contents:write" in cb.json()["missing_permissions"]

    cfg = await client.put(
        "/v1/github/config",
        json={"repository_full_name": "acme/agent-repo"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert cfg.status_code == 403
    assert "contents:write" in cfg.json()["detail"]


async def test_token_never_stored_or_leaked_and_is_least_privilege(client, fake_github):
    await _connect_and_configure(client, repo="acme/agent-repo")
    await _seed_classified_failure_run(
        "run-sec-1",
        assertion_spec={"must_call_tools": ["lookup_order"], "no_exception": True, "rationale": "x", "model": "m"},
    )
    resp = await client.post(
        "/v1/runs/run-sec-1/open-pr",
        json={"entrypoint": "agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert resp.status_code == 200
    assert "ghs_test_secret_token" not in resp.text

    write_token_reqs = [
        req for req in fake_github.token_requests if req.get("repositories") == ["agent-repo"]
    ]
    assert len(write_token_reqs) == 1
    assert write_token_reqs[0]["permissions"] == {
        "contents": "write",
        "pull_requests": "write",
    }

    override = app.dependency_overrides[get_db]
    async for db in override():
        inst = await db.scalar(select(GitHubInstallation))
        assert "ghs_test_secret_token" not in json.dumps(inst.permissions)
        audits = list(await db.scalars(select(GitHubAuditLog)))
        for entry in audits:
            assert "ghs_test_secret_token" not in json.dumps(entry.details)


# --- 4. Permission revocation & webhook handling -----------------------------


async def test_revocation_blocks_future_operations_and_uninstalls_if_requested(client, fake_github):
    await _connect_and_configure(client, repo="acme/agent-repo")
    await _seed_classified_failure_run(
        "run-revoke-1",
        assertion_spec={"must_call_tools": ["lookup_order"], "no_exception": True, "rationale": "x", "model": "m"},
    )

    revoke_resp = await client.post(
        "/v1/github/revoke",
        json={"uninstall_on_github": True},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert revoke_resp.status_code == 200
    assert revoke_resp.json()["status"] == "revoked"
    assert revoke_resp.json()["revoked_at"] is not None
    assert 1001 in fake_github.deleted_installations

    pr_resp = await client.post(
        "/v1/runs/run-revoke-1/open-pr",
        json={"entrypoint": "agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert pr_resp.status_code == 403

    repos_resp = await client.get("/v1/github/repositories", headers=auth_headers())
    assert repos_resp.status_code == 403


async def test_webhook_verifies_signature_and_handles_uninstall_and_repo_removal(client, fake_github):
    await _connect_and_configure(client, repo="acme/agent-repo")

    removed_payload = json.dumps(
        {
            "action": "removed",
            "installation": {"id": 1001},
            "repository_selection": "selected",
            "repositories_added": [],
            "repositories_removed": [{"full_name": "acme/agent-repo"}],
        }
    ).encode("utf-8")

    bad_sig_resp = await client.post(
        "/v1/github/webhook",
        content=removed_payload,
        headers={"X-GitHub-Event": "installation_repositories", "X-Hub-Signature-256": "sha256=bad"},
    )
    assert bad_sig_resp.status_code == 401

    sig = hmac.new(TEST_WEBHOOK_SECRET.encode("utf-8"), removed_payload, hashlib.sha256).hexdigest()
    ok_remove = await client.post(
        "/v1/github/webhook",
        content=removed_payload,
        headers={
            "X-GitHub-Event": "installation_repositories",
            "X-Hub-Signature-256": f"sha256={sig}",
        },
    )
    assert ok_remove.status_code == 200

    status_after_remove = await client.get("/v1/github/status", headers=auth_headers())
    assert status_after_remove.json()["config"]["repository_full_name"] is None
    assert status_after_remove.json()["installation"]["repositories"] == ["acme/pkg-repo"]

    deleted_payload = json.dumps({"action": "deleted", "installation": {"id": 1001}}).encode("utf-8")
    del_sig = hmac.new(TEST_WEBHOOK_SECRET.encode("utf-8"), deleted_payload, hashlib.sha256).hexdigest()
    ok_del = await client.post(
        "/v1/github/webhook",
        content=deleted_payload,
        headers={"X-GitHub-Event": "installation", "X-Hub-Signature-256": f"sha256={del_sig}"},
    )
    assert ok_del.status_code == 200
    status_after_del = await client.get("/v1/github/status", headers=auth_headers())
    assert status_after_del.json()["installation"]["status"] == "revoked"


# --- 5, 6, 7, 8, 9. Branch, fixture, test, spec, PR creation & configurability -


async def test_open_pr_generates_and_commits_fixture_test_and_spec_with_links(
    client, fake_github, monkeypatch
):
    await _connect_and_configure(client, repo="acme/agent-repo")
    await _seed_classified_failure_run("run-gen-pr", assertion_spec=None)

    def fake_generate_spec(trace_summary, diagnosis_text, failure_class, settings):
        return AssertionSpec(
            must_call_tools=["lookup_order"],
            must_not_call_tools=[],
            max_steps=3,
            no_exception=True,
            rationale="Must look up the order instead of guessing.",
            model="claude-sonnet-4-6",
        )

    monkeypatch.setattr("app.testgen.generate_assertion_spec", fake_generate_spec)
    monkeypatch.setattr("app.github_pr.generate_assertion_spec", fake_generate_spec)

    # Also test passing generate_fn via open_pr_for_run isn't needed if monkeypatched on app.testgen
    # wait: testgen.py binds default generate_fn at definition time, so patch runs/testgen or use spec
    # Let's verify default parameter binding: patch runs_router? No, testgen.py imported generate_assertion_spec!
    # Re-seed with monkeypatch on app.testgen.generate_test_files_for_run or pre-existing vs direct call:
    # Let's monkeypatch generate_test_files_for_run's default by patching app.assertion_spec? No, testgen.py did `generate_fn=generate_assertion_spec`.
    # Wait: let's test the real generate_assertion_spec_for_run path by patching anthropic/setting or patching app.testgen.generate_assertion_spec_for_run!
    async def fake_gen_spec_for_run(run, session, settings, *, generate_fn=None):
        spec = fake_generate_spec("", "", run.failure_class, settings)
        run.diagnosis = {**(run.diagnosis or {}), "assertion_spec": spec.to_dict()}
        await session.commit()
        return spec

    monkeypatch.setattr("app.testgen.generate_assertion_spec_for_run", fake_gen_spec_for_run)

    resp = await client.post(
        "/v1/runs/run-gen-pr/open-pr",
        json={"entrypoint": "examples.byo_agent.agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["action"] == "created"
    assert body["pr_number"] == 1
    assert body["pr_url"] == "https://github.com/acme/agent-repo/pull/1"
    assert body["branch_name"] == "agentreplay/regression-run_gen_pr"
    assert body["base_branch"] == "main"
    assert body["fixture_path"] == "tests/agentreplay/fixture_run_gen_pr.py"
    assert body["test_path"] == "tests/agentreplay/test_run_gen_pr.py"
    assert body["spec_path"] == "tests/agentreplay/specs/run_gen_pr.json"
    assert set(body["files_committed"]) == {
        "tests/agentreplay/fixture_run_gen_pr.py",
        "tests/agentreplay/test_run_gen_pr.py",
        "tests/agentreplay/specs/run_gen_pr.json",
    }

    branch_files = fake_github.get_branch_files("acme/agent-repo", "agentreplay/regression-run_gen_pr")
    fixture_src = branch_files["tests/agentreplay/fixture_run_gen_pr.py"]
    test_src = branch_files["tests/agentreplay/test_run_gen_pr.py"]
    spec_json = json.loads(branch_files["tests/agentreplay/specs/run_gen_pr.json"])

    ast.parse(fixture_src)
    ast.parse(test_src)
    assert "from fixture_run_gen_pr import RECORDED_INPUT, TOOL_SPANS" in test_src
    assert "MUST_CALL_TOOLS = ['lookup_order']" in test_src
    assert spec_json["run_id"] == "run-gen-pr"
    assert spec_json["assertion_spec"]["must_call_tools"] == ["lookup_order"]

    pr = fake_github.repos["acme/agent-repo"]["pulls"][0]
    assert "https://app.agentreplay.test/runs/run-gen-pr" in pr["body"]
    assert "https://app.agentreplay.test/runs/run-gen-pr#diagnosis" in pr["body"]
    assert "https://app.agentreplay.test/runs/run-gen-pr#span-run-gen-pr-tool-1" in pr["body"]
    assert "tool_execution_error" in pr["body"]
    assert "<!-- agentreplay:run-id:run-gen-pr:project-id:test-project -->" in pr["body"]


async def test_configurable_paths_naming_and_dotted_import_when_package_init_exists(
    client, fake_github
):
    await _connect_and_configure(
        client,
        repo="acme/pkg-repo",
        config_overrides={
            "test_dir": "tests/agentreplay",
            "fixture_dir": "tests/agentreplay",
            "spec_dir": "tests/agentreplay/specs",
            "test_filename_template": "test_{failure_class}_{short_run_id}.py",
            "fixture_filename_template": "fx_{slug}.py",
            "spec_filename_template": "spec_{slug}.json",
            "branch_name_template": "repro/{failure_class}/{slug}",
            "pr_title_template": "Repro {failure_class} for {run_id}",
        },
    )
    await _seed_classified_failure_run(
        "run-pkg-1",
        assertion_spec={
            "must_call_tools": ["lookup_order"],
            "must_not_call_tools": [],
            "max_steps": 3,
            "no_exception": True,
            "rationale": "r",
            "model": "m",
        },
    )

    resp = await client.post(
        "/v1/runs/run-pkg-1/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["base_branch"] == "develop"
    assert body["branch_name"] == "repro/tool_execution_error/run_pkg_1"
    assert body["pr_title"] == "Repro tool_execution_error for run-pkg-1"
    assert body["test_path"] == "tests/agentreplay/test_tool_execution_error_run_pkg_1.py"
    assert body["fixture_path"] == "tests/agentreplay/fx_run_pkg_1.py"
    assert body["spec_path"] == "tests/agentreplay/specs/spec_run_pkg_1.json"
    assert "from tests.agentreplay.fx_run_pkg_1 import RECORDED_INPUT, TOOL_SPANS" in body["test_source"]


# --- 10, 11, 12. Idempotency, updates, interrupted recovery & concurrency ----


async def test_idempotent_regeneration_and_updates_existing_pr(client, fake_github):
    await _connect_and_configure(client, repo="acme/agent-repo")
    await _seed_classified_failure_run(
        "run-idem-1",
        assertion_spec={
            "must_call_tools": ["lookup_order"],
            "must_not_call_tools": [],
            "max_steps": 3,
            "no_exception": True,
            "rationale": "initial",
            "model": "m",
        },
    )

    first = await client.post(
        "/v1/runs/run-idem-1/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert first.status_code == 200
    assert first.json()["action"] == "created"
    commits_after_first = fake_github.commit_counter

    # Exact repeat -> no new commit, no new PR
    second = await client.post(
        "/v1/runs/run-idem-1/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert second.status_code == 200
    assert second.json()["action"] == "unchanged"
    assert second.json()["pr_number"] == 1
    assert fake_github.commit_counter == commits_after_first
    assert len(fake_github.repos["acme/agent-repo"]["pulls"]) == 1

    # Update assertion spec on the run -> updates existing PR #1 instead of creating PR #2
    override = app.dependency_overrides[get_db]
    async for db in override():
        run = await db.get(Run, "run-idem-1")
        run.diagnosis = {
            **run.diagnosis,
            "assertion_spec": {
                "must_call_tools": ["lookup_order"],
                "must_not_call_tools": ["cancel_order"],
                "max_steps": 2,
                "no_exception": True,
                "rationale": "updated spec",
                "model": "m",
            },
        }
        await db.commit()

    third = await client.post(
        "/v1/runs/run-idem-1/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert third.status_code == 200
    assert third.json()["action"] == "updated"
    assert third.json()["pr_number"] == 1
    assert fake_github.commit_counter == commits_after_first + 1
    assert len(fake_github.repos["acme/agent-repo"]["pulls"]) == 1
    branch_files = fake_github.get_branch_files("acme/agent-repo", "agentreplay/regression-run_idem_1")
    assert "MUST_NOT_CALL_TOOLS = ['cancel_order']" in branch_files["tests/agentreplay/test_run_idem_1.py"]


async def test_interrupted_operation_recovers_existing_branch_and_pr_without_duplicates(
    client, fake_github
):
    await _connect_and_configure(client, repo="acme/agent-repo")
    await _seed_classified_failure_run(
        "run-recover-1",
        assertion_spec={
            "must_call_tools": ["lookup_order"],
            "must_not_call_tools": [],
            "max_steps": 3,
            "no_exception": True,
            "rationale": "r",
            "model": "m",
        },
    )

    # Simulate an interrupted previous run where GitHub already has the branch and open PR,
    # while AgentReplay DB has no GeneratedTestPR row yet.
    repo = fake_github.repos["acme/agent-repo"]
    repo["refs"]["agentreplay/regression-run_recover_1"] = repo["refs"]["main"]
    fake_github.pull_counter += 1
    repo["pulls"].append(
        {
            "number": fake_github.pull_counter,
            "html_url": f"https://github.com/acme/agent-repo/pull/{fake_github.pull_counter}",
            "state": "open",
            "merged": False,
            "title": "Old interrupted title",
            "body": "Old body <!-- agentreplay:run-id:run-recover-1:project-id:test-project -->",
            "head": {"ref": "agentreplay/regression-run_recover_1"},
            "base": {"ref": "main"},
        }
    )

    resp = await client.post(
        "/v1/runs/run-recover-1/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert resp.status_code == 200
    assert resp.json()["pr_number"] == 1
    assert resp.json()["action"] == "updated"
    assert len(repo["pulls"]) == 1


async def test_concurrent_open_pr_requests_create_single_pr(client, fake_github):
    await _connect_and_configure(client, repo="acme/agent-repo")
    await _seed_classified_failure_run(
        "run-concurrent-1",
        assertion_spec={
            "must_call_tools": ["lookup_order"],
            "must_not_call_tools": [],
            "max_steps": 3,
            "no_exception": True,
            "rationale": "r",
            "model": "m",
        },
    )

    r1, r2 = await asyncio.gather(
        client.post(
            "/v1/runs/run-concurrent-1/open-pr",
            json={"entrypoint": "my_agent:run"},
            headers=viewer_headers(project_id=TEST_PROJECT_ID),
        ),
        client.post(
            "/v1/runs/run-concurrent-1/open-pr",
            json={"entrypoint": "my_agent:run"},
            headers=viewer_headers(project_id=TEST_PROJECT_ID),
        ),
    )
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert {r1.json()["action"], r2.json()["action"]} == {"created", "unchanged"}
    assert r1.json()["pr_number"] == r2.json()["pr_number"] == 1
    assert len(fake_github.repos["acme/agent-repo"]["pulls"]) == 1


# --- 13, 14, 15, 16. Failures, retries, validation, tenant isolation --------


async def test_transient_github_errors_and_rate_limits_retry_cleanly(client, fake_github):
    await _connect_and_configure(client, repo="acme/agent-repo")
    await _seed_classified_failure_run(
        "run-retry-1",
        assertion_spec={
            "must_call_tools": ["lookup_order"],
            "must_not_call_tools": [],
            "max_steps": 3,
            "no_exception": True,
            "rationale": "r",
            "model": "m",
        },
    )

    fake_github.transient_failures.append(("POST", r"/git/blobs$", 503, None))
    fake_github.transient_failures.append(("POST", r"/pulls$", 429, "1"))

    resp = await client.post(
        "/v1/runs/run-retry-1/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert resp.status_code == 200
    assert resp.json()["pr_number"] == 1

    # Exhausting all retries returns 429 with Retry-After
    fake_github.transient_failures.extend(
        [
            ("GET", r"/app/installations/1001$", 429, "7"),
            ("GET", r"/app/installations/1001$", 429, "7"),
            ("GET", r"/app/installations/1001$", 429, "7"),
        ]
    )
    exhausted = await client.post(
        "/v1/runs/run-retry-1/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert exhausted.status_code == 429
    assert exhausted.headers.get("retry-after") == "7"


@pytest.mark.parametrize(
    "bad_config",
    [
        {"test_dir": "../escape"},
        {"test_dir": "/abs/path"},
        {"fixture_dir": ".git/hooks"},
        {"spec_dir": "a\\b"},
        {"test_filename_template": "not-python.py"},
        {"fixture_filename_template": "1bad.py"},
        {"spec_filename_template": "spec.txt"},
        {"branch_name_template": "bad..branch"},
        {"branch_name_template": "bad/{evil}"},
        {"test_filename_template": "test_{slug.__class__}.py"},
        {"commit_fixture": False, "commit_test": False, "commit_spec": False},
    ],
)
async def test_invalid_path_and_naming_configs_rejected_with_400(client, fake_github, bad_config):
    await _connect_and_configure(client, repo="acme/agent-repo")
    resp = await client.put(
        "/v1/github/config",
        json={"repository_full_name": "acme/agent-repo", **bad_config},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert resp.status_code == 400


async def test_rejects_unclassified_non_failed_and_cross_tenant_runs(client, fake_github):
    await _connect_and_configure(client, repo="acme/agent-repo")
    await _seed_classified_failure_run("run-ok", status="ok", classification_status="none")
    await _seed_classified_failure_run("run-unclassified", status="failure", classification_status="none")

    ok_resp = await client.post(
        "/v1/runs/run-ok/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert ok_resp.status_code == 409

    unclassified_resp = await client.post(
        "/v1/runs/run-unclassified/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert unclassified_resp.status_code == 409

    await _seed_classified_failure_run(
        "run-tenant-1",
        assertion_spec={"must_call_tools": ["lookup_order"], "no_exception": True, "rationale": "r", "model": "m"},
    )
    cross_tenant = await client.post(
        "/v1/runs/run-tenant-1/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=auth_headers(OTHER_API_KEY),
    )
    assert cross_tenant.status_code == 404


# --- 18. Committed PR files actually run RED in pytest for the right reason -


async def test_committed_pr_files_run_red_on_classified_failure_and_green_on_fix(
    client, fake_github, tmp_path
):
    await _connect_and_configure(client, repo="acme/agent-repo")
    await _seed_classified_failure_run(
        "run-e2e-pr",
        assertion_spec={
            "must_call_tools": ["lookup_order"],
            "must_not_call_tools": [],
            "max_steps": 3,
            "no_exception": True,
            "rationale": "Must call lookup_order rather than guessing.",
            "model": "claude-sonnet-4-6",
        },
    )

    resp = await client.post(
        "/v1/runs/run-e2e-pr/open-pr",
        json={"entrypoint": "my_target_agent.bot:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert resp.status_code == 200
    body = resp.json()

    # Check out the exact committed files from the fake GitHub PR branch into tmp_path
    committed = fake_github.get_branch_files("acme/agent-repo", body["branch_name"])
    for rel_path, content in committed.items():
        target = tmp_path / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)

    pkg_dir = tmp_path / "my_target_agent"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("")

    # 1. Regressed agent matching the classified failure (skips lookup_order) -> MUST FAIL RED
    (pkg_dir / "bot.py").write_text(
        textwrap.dedent(
            """
            import agentreplay

            @agentreplay.tool(name="lookup_order")
            def lookup_order(order_id: str) -> dict:
                raise RuntimeError("real tool must not run during replay")

            def run(payload: dict) -> str:
                return "Your order is probably shipped."
            """
        )
    )

    import os

    env = {**os.environ, "PYTHONPATH": f"{tmp_path}:{REPO_ROOT}"}
    red = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path / body["test_path"]), "-q"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
        timeout=60,
    )
    assert red.returncode != 0, f"expected red test:\n{red.stdout}\n{red.stderr}"
    assert "expected these tools to be called but they weren't: ['lookup_order']" in red.stdout
    assert "ModuleNotFoundError" not in red.stdout and "ImportError" not in red.stdout

    # 2. Fixed agent calls lookup_order (served from committed fixture) -> MUST PASS GREEN
    (pkg_dir / "bot.py").write_text(
        textwrap.dedent(
            """
            import agentreplay

            @agentreplay.tool(name="lookup_order")
            def lookup_order(order_id: str) -> dict:
                raise RuntimeError("real tool must not run during replay")

            def run(payload: dict) -> str:
                info = lookup_order(payload["order_id"])
                return f"Order status: {info['status']}"
            """
        )
    )

    green = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path / body["test_path"]), "-q"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
        timeout=60,
    )
    assert green.returncode == 0, f"expected green test:\n{green.stdout}\n{green.stderr}"
    assert "1 passed" in green.stdout


async def test_get_run_pr_returns_metadata_and_respects_tenant_scope(client, fake_github):
    await _connect_and_configure(client, repo="acme/agent-repo")
    await _seed_classified_failure_run(
        "run-get-pr",
        assertion_spec={
            "must_call_tools": ["lookup_order"],
            "must_not_call_tools": [],
            "max_steps": 3,
            "no_exception": True,
            "rationale": "r",
            "model": "m",
        },
    )

    none_yet = await client.get("/v1/runs/run-get-pr/pr", headers=auth_headers())
    assert none_yet.status_code == 404

    created = await client.post(
        "/v1/runs/run-get-pr/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert created.status_code == 200

    fetched = await client.get("/v1/runs/run-get-pr/pr", headers=auth_headers())
    assert fetched.status_code == 200
    assert fetched.json()["pr_number"] == 1
    assert fetched.json()["pr_url"] == "https://github.com/acme/agent-repo/pull/1"

    other_tenant = await client.get(
        "/v1/runs/run-get-pr/pr", headers=auth_headers(OTHER_API_KEY)
    )
    assert other_tenant.status_code == 404


async def test_closed_prior_pr_resets_branch_and_opens_new_pr(client, fake_github):
    await _connect_and_configure(client, repo="acme/agent-repo")
    await _seed_classified_failure_run(
        "run-closed-pr",
        assertion_spec={
            "must_call_tools": ["lookup_order"],
            "must_not_call_tools": [],
            "max_steps": 3,
            "no_exception": True,
            "rationale": "r",
            "model": "m",
        },
    )

    first = await client.post(
        "/v1/runs/run-closed-pr/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert first.status_code == 200
    assert first.json()["pr_number"] == 1

    fake_github.repos["acme/agent-repo"]["pulls"][0]["state"] = "closed"

    reopened = await client.post(
        "/v1/runs/run-closed-pr/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert reopened.status_code == 200
    assert reopened.json()["action"] == "created"
    assert reopened.json()["pr_number"] == 2


async def test_separate_fixture_and_test_dirs_execute_cleanly_in_pytest(
    client, fake_github, tmp_path
):
    await _connect_and_configure(
        client,
        repo="acme/agent-repo",
        config_overrides={
            "test_dir": "tests/regressions",
            "fixture_dir": "tests/fixtures",
            "spec_dir": "tests/specs",
        },
    )
    await _seed_classified_failure_run(
        "run-sep-dirs",
        assertion_spec={
            "must_call_tools": ["lookup_order"],
            "must_not_call_tools": [],
            "max_steps": 3,
            "no_exception": True,
            "rationale": "r",
            "model": "m",
        },
    )

    resp = await client.post(
        "/v1/runs/run-sep-dirs/open-pr",
        json={"entrypoint": "sep_agent.bot:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "from tests.fixtures.fixture_run_sep_dirs import RECORDED_INPUT, TOOL_SPANS" in body["test_source"]

    committed = fake_github.get_branch_files("acme/agent-repo", body["branch_name"])
    for rel_path, content in committed.items():
        target = tmp_path / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)

    pkg = tmp_path / "sep_agent"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "bot.py").write_text(
        textwrap.dedent(
            """
            import agentreplay

            @agentreplay.tool(name="lookup_order")
            def lookup_order(order_id: str) -> dict:
                raise RuntimeError("real tool must not run")

            def run(payload: dict) -> str:
                return "no tool call"
            """
        )
    )

    import os

    env = {**os.environ, "PYTHONPATH": f"{tmp_path}:{REPO_ROOT}"}
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path / body["test_path"]), "-q"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
        timeout=60,
    )
    assert proc.returncode != 0
    assert "expected these tools to be called but they weren't: ['lookup_order']" in proc.stdout
    assert "ModuleNotFoundError" not in proc.stdout


async def test_webhook_suspend_unsuspend_and_permissions_update(client, fake_github):
    await _connect_and_configure(client, repo="acme/agent-repo")

    def _send_wh(event: str, body: dict):
        raw = json.dumps(body).encode("utf-8")
        sig = hmac.new(TEST_WEBHOOK_SECRET.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        return client.post(
            "/v1/github/webhook",
            content=raw,
            headers={"X-GitHub-Event": event, "X-Hub-Signature-256": f"sha256={sig}"},
        )

    assert (await _send_wh("installation", {"action": "suspend", "installation": {"id": 1001}})).status_code == 200
    s1 = await client.get("/v1/github/status", headers=auth_headers())
    assert s1.json()["installation"]["status"] == "suspended"

    assert (await _send_wh("installation", {"action": "unsuspend", "installation": {"id": 1001}})).status_code == 200
    s2 = await client.get("/v1/github/status", headers=auth_headers())
    assert s2.json()["installation"]["status"] == "active"

    assert (
        await _send_wh(
            "installation",
            {
                "action": "new_permissions_accepted",
                "installation": {"id": 1001, "permissions": {"contents": "read", "pull_requests": "write"}},
            },
        )
    ).status_code == 200
    s3 = await client.get("/v1/github/status", headers=auth_headers())
    assert s3.json()["installation"]["has_required_permissions"] is False
    assert "contents:write" in s3.json()["installation"]["missing_permissions"]


async def test_error_messages_and_audit_logs_redact_tokens(client, fake_github, monkeypatch):
    await _connect_and_configure(client, repo="acme/agent-repo")
    await _seed_classified_failure_run(
        "run-redact-1",
        assertion_spec={
            "must_call_tools": ["lookup_order"],
            "must_not_call_tools": [],
            "max_steps": 3,
            "no_exception": True,
            "rationale": "r",
            "model": "m",
        },
    )

    orig_handler = fake_github.handler

    def leaky_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/pulls"):
            return httpx.Response(
                422,
                json={"message": "Failed with Bearer secret_abc_123 and ghs_leakedToken999"},
            )
        return orig_handler(request)

    transport = httpx.MockTransport(leaky_handler)
    leaky_client = httpx.AsyncClient(transport=transport, base_url="https://api.github.com")
    orig_init = GitHubAppClient.__init__

    async def _noop_sleep(_s: float) -> None:
        return None

    def _patched_init(self, settings: Settings, **kwargs):
        kwargs["client"] = leaky_client
        kwargs["sleep_fn"] = _noop_sleep
        orig_init(self, settings, **kwargs)

    monkeypatch.setattr(GitHubAppClient, "__init__", _patched_init)

    resp = await client.post(
        "/v1/runs/run-redact-1/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert resp.status_code == 409
    assert "ghs_leakedToken999" not in resp.text
    assert "secret_abc_123" not in resp.text
    assert "[REDACTED]" in resp.text

    audit_resp = await client.get("/v1/github/audit", headers=auth_headers())
    failed_events = [e for e in audit_resp.json()["events"] if e["action"] == "pr_failed"]
    assert failed_events
    assert "ghs_leakedToken999" not in json.dumps(failed_events[0])
    assert "secret_abc_123" not in json.dumps(failed_events[0])


# --- Security & correctness regression tests ---------------------------------


async def test_unrelated_open_pr_on_same_branch_is_never_adopted_or_updated(client, fake_github):
    await _connect_and_configure(client, repo="acme/agent-repo")
    await _seed_classified_failure_run(
        "run-unrelated-1",
        assertion_spec={
            "must_call_tools": ["lookup_order"],
            "must_not_call_tools": [],
            "max_steps": 3,
            "no_exception": True,
            "rationale": "r",
            "model": "m",
        },
    )

    repo = fake_github.repos["acme/agent-repo"]
    repo["refs"]["agentreplay/regression-run_unrelated_1"] = repo["refs"]["main"]
    fake_github.pull_counter += 1
    repo["pulls"].append(
        {
            "number": fake_github.pull_counter,
            "html_url": f"https://github.com/acme/agent-repo/pull/{fake_github.pull_counter}",
            "state": "open",
            "merged": False,
            "title": "Human developer PR",
            "body": "Unrelated user PR without AgentReplay marker",
            "head": {"ref": "agentreplay/regression-run_unrelated_1"},
            "base": {"ref": "main"},
        }
    )
    commits_before = fake_github.commit_counter

    resp = await client.post(
        "/v1/runs/run-unrelated-1/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert resp.status_code == 409
    assert "unrelated open pull request" in resp.json()["detail"]
    assert fake_github.commit_counter == commits_before
    assert len(repo["pulls"]) == 1
    assert repo["pulls"][0]["title"] == "Human developer PR"
    assert repo["pulls"][0]["body"] == "Unrelated user PR without AgentReplay marker"


async def test_pr_race_recovery_refuses_unrelated_open_pr(client, fake_github, monkeypatch):
    await _connect_and_configure(client, repo="acme/agent-repo")
    await _seed_classified_failure_run(
        "run-race-unrelated",
        assertion_spec={
            "must_call_tools": ["lookup_order"],
            "must_not_call_tools": [],
            "max_steps": 3,
            "no_exception": True,
            "rationale": "r",
            "model": "m",
        },
    )

    call_count = 0

    async def raced_list(self, token, owner, repo_name, *, head_owner, branch):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return []
        return [
            {
                "number": 99,
                "html_url": "https://github.com/acme/agent-repo/pull/99",
                "state": "open",
                "title": "Someone else's PR",
                "body": "No marker here",
                "head": {"ref": branch},
                "base": {"ref": "main"},
            }
        ]

    async def raced_create_pull(self, *args, **kwargs):
        from app.github_app import GitHubConflictError

        raise GitHubConflictError("A pull request already exists")

    patched_updates: List[int] = []

    async def spy_update_pull(self, token, owner, repo_name, pr_number, *, title, body):
        patched_updates.append(pr_number)
        return {}

    monkeypatch.setattr(GitHubAppClient, "list_open_pulls_for_head", raced_list)
    monkeypatch.setattr(GitHubAppClient, "create_pull", raced_create_pull)
    monkeypatch.setattr(GitHubAppClient, "update_pull", spy_update_pull)

    resp = await client.post(
        "/v1/runs/run-race-unrelated/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert resp.status_code == 409
    assert "unrelated open pull request" in resp.json()["detail"]
    assert patched_updates == []


async def test_install_callback_fails_closed_when_oauth_config_missing(
    client, fake_github, monkeypatch
):
    url_resp = await client.post(
        "/v1/github/install-url", headers=viewer_headers(project_id=TEST_PROJECT_ID)
    )
    assert url_resp.status_code == 200
    state = parse_qs(urlparse(url_resp.json()["install_url"]).query)["state"][0]

    monkeypatch.delenv("AGENTREPLAY_INGEST_GITHUB_APP_CLIENT_ID")
    monkeypatch.delenv("AGENTREPLAY_INGEST_GITHUB_APP_CLIENT_SECRET")

    status_resp = await client.get("/v1/github/status", headers=auth_headers())
    assert status_resp.status_code == 200
    assert status_resp.json()["app_configured"] is False

    install_url_blocked = await client.post(
        "/v1/github/install-url", headers=viewer_headers(project_id=TEST_PROJECT_ID)
    )
    assert install_url_blocked.status_code == 503

    cb_resp = await client.post(
        "/v1/github/installations/callback",
        json={
            "installation_id": 1001,
            "setup_action": "install",
            "state": state,
            "code": "valid_code",
        },
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert cb_resp.status_code == 503
    assert "CLIENT_ID" in cb_resp.json()["detail"]

    direct_client = GitHubAppClient(Settings())
    with pytest.raises(GitHubConfigError):
        await direct_client.verify_user_has_installation(code="valid_code", installation_id=1001)


async def test_install_callback_fails_closed_when_oauth_code_missing(client, fake_github):
    url_resp = await client.post(
        "/v1/github/install-url", headers=viewer_headers(project_id=TEST_PROJECT_ID)
    )
    state = parse_qs(urlparse(url_resp.json()["install_url"]).query)["state"][0]

    missing_code = await client.post(
        "/v1/github/installations/callback",
        json={"installation_id": 1001, "setup_action": "install", "state": state},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert missing_code.status_code == 401
    assert "code" in missing_code.json()["detail"].lower()


@pytest.mark.parametrize("bad_action", ["", "admin", "delete", "bogus"])
async def test_install_callback_rejects_invalid_setup_actions(client, fake_github, bad_action):
    url_resp = await client.post(
        "/v1/github/install-url", headers=viewer_headers(project_id=TEST_PROJECT_ID)
    )
    state = parse_qs(urlparse(url_resp.json()["install_url"]).query)["state"][0]

    resp = await client.post(
        "/v1/github/installations/callback",
        json={
            "installation_id": 1001,
            "setup_action": bad_action,
            "state": state,
            "code": "valid_code",
        },
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert resp.status_code == 400
    assert "setup_action" in resp.json()["detail"]


async def test_concurrent_install_callbacks_consume_nonce_atomically(client, fake_github):
    url_resp = await client.post(
        "/v1/github/install-url", headers=viewer_headers(project_id=TEST_PROJECT_ID)
    )
    state = parse_qs(urlparse(url_resp.json()["install_url"]).query)["state"][0]

    r1, r2 = await asyncio.gather(
        client.post(
            "/v1/github/installations/callback",
            json={
                "installation_id": 1001,
                "setup_action": "install",
                "state": state,
                "code": "valid_code",
            },
            headers=viewer_headers(project_id=TEST_PROJECT_ID),
        ),
        client.post(
            "/v1/github/installations/callback",
            json={
                "installation_id": 1001,
                "setup_action": "install",
                "state": state,
                "code": "valid_code",
            },
            headers=viewer_headers(project_id=TEST_PROJECT_ID),
        ),
    )
    statuses = sorted([r1.status_code, r2.status_code])
    assert statuses == [200, 401]


async def test_github_client_blocks_token_leakage_to_untrusted_hosts(fake_github):
    gh = GitHubAppClient(Settings())
    requests_before = len(fake_github.request_log)

    for bad_url in [
        "https://evil.example.com/steal",
        "http://api.github.com/repos/acme/agent-repo",
        "https://api.github.com.evil.com/repos/acme/agent-repo",
        "https://api.github.com@evil.example.com/repos/acme/agent-repo",
        "//evil.example.com/steal",
        "repos/acme/agent-repo",
        GITHUB_OAUTH_ACCESS_TOKEN_URL,
    ]:
        with pytest.raises(GitHubValidationError):
            await gh._request("GET", bad_url, token="ghs_super_secret")

    with pytest.raises(GitHubValidationError):
        await gh._request(
            "POST",
            GITHUB_OAUTH_ACCESS_TOKEN_URL,
            token="ghs_super_secret",
            allow_oauth_exchange=True,
        )
    with pytest.raises(GitHubValidationError):
        await gh._request(
            "POST",
            GITHUB_OAUTH_ACCESS_TOKEN_URL,
            extra_headers={"Authorization": "Bearer ghs_super_secret"},
            allow_oauth_exchange=True,
        )

    assert len(fake_github.request_log) == requests_before

    assert await gh.verify_user_has_installation(code="valid_code", installation_id=1001) is True
    assert fake_github.oauth_exchange_headers
    assert "authorization" not in fake_github.oauth_exchange_headers[-1]


async def test_audit_actor_attribution_for_viewer_and_api_key_callers(client, fake_github):
    await _connect_and_configure(client, repo="acme/agent-repo")
    await _seed_classified_failure_run(
        "run-actor-1",
        assertion_spec={
            "must_call_tools": ["lookup_order"],
            "must_not_call_tools": [],
            "max_steps": 3,
            "no_exception": True,
            "rationale": "r",
            "model": "m",
        },
    )

    # 1. Viewer-service caller uses verified email
    viewer_pr = await client.post(
        "/v1/runs/run-actor-1/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert viewer_pr.status_code == 200

    # 2. API-key caller with forged X-Viewer-Email must be attributed as "api_key"
    spoofed_headers = {**auth_headers(), "X-Viewer-Email": "spoofed@evil.com"}
    cfg_resp = await client.put(
        "/v1/github/config",
        json={"repository_full_name": "acme/agent-repo", "test_dir": "tests/custom"},
        headers=spoofed_headers,
    )
    assert cfg_resp.status_code == 200

    api_pr = await client.post(
        "/v1/runs/run-actor-1/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=spoofed_headers,
    )
    assert api_pr.status_code == 200

    revoke_resp = await client.post(
        "/v1/github/revoke",
        json={"uninstall_on_github": False},
        headers=spoofed_headers,
    )
    assert revoke_resp.status_code == 200

    audit_resp = await client.get("/v1/github/audit", headers=auth_headers())
    events = audit_resp.json()["events"]
    actors_by_action = [(e["action"], e["actor"]) for e in events]
    assert ("pr_created", OWNER_EMAIL) in actors_by_action
    assert ("repo_configured", "api_key") in actors_by_action
    assert ("pr_updated", "api_key") in actors_by_action
    assert ("access_revoked", "api_key") in actors_by_action
    assert all(e["actor"] != "spoofed@evil.com" for e in events)


async def test_requires_dedicated_github_state_secret_not_viewer_token(
    client, fake_github, monkeypatch
):
    monkeypatch.delenv("AGENTREPLAY_INGEST_GITHUB_STATE_SECRET")

    status_resp = await client.get("/v1/github/status", headers=auth_headers())
    assert status_resp.status_code == 200
    assert status_resp.json()["app_configured"] is False

    install_resp = await client.post(
        "/v1/github/install-url", headers=viewer_headers(project_id=TEST_PROJECT_ID)
    )
    assert install_resp.status_code == 503
    assert "AGENTREPLAY_INGEST_GITHUB_STATE_SECRET" in install_resp.json()["detail"]

    cb_resp = await client.post(
        "/v1/github/installations/callback",
        json={
            "installation_id": 1001,
            "setup_action": "install",
            "state": "some.state",
            "code": "valid_code",
        },
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert cb_resp.status_code == 503
    assert "AGENTREPLAY_INGEST_GITHUB_STATE_SECRET" in cb_resp.json()["detail"]


async def test_install_callback_supports_setup_action_update_and_syncs_repos(
    client, fake_github
):
    await _connect_and_configure(client, repo="acme/agent-repo")

    fake_github.installations[1001]["repos"] = [
        {"id": 2, "full_name": "acme/pkg-repo", "default_branch": "develop", "private": False}
    ]
    url_resp = await client.post(
        "/v1/github/install-url", headers=viewer_headers(project_id=TEST_PROJECT_ID)
    )
    assert url_resp.status_code == 200
    state = parse_qs(urlparse(url_resp.json()["install_url"]).query)["state"][0]

    update_resp = await client.post(
        "/v1/github/installations/callback",
        json={
            "installation_id": 1001,
            "setup_action": "update",
            "state": state,
            "code": "valid_code",
        },
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert update_resp.status_code == 200
    assert update_resp.json()["status"] == "active"
    assert update_resp.json()["repositories"] == ["acme/pkg-repo"]

    status_resp = await client.get("/v1/github/status", headers=auth_headers())
    assert status_resp.status_code == 200
    assert status_resp.json()["config"]["repository_full_name"] is None

    audit_resp = await client.get("/v1/github/audit", headers=auth_headers())
    assert any(e["action"] == "install_updated" for e in audit_resp.json()["events"])


async def test_install_callback_update_rejects_invalid_requests(client, fake_github):
    url_resp = await client.post(
        "/v1/github/install-url", headers=viewer_headers(project_id=TEST_PROJECT_ID)
    )
    state = parse_qs(urlparse(url_resp.json()["install_url"]).query)["state"][0]

    missing_code = await client.post(
        "/v1/github/installations/callback",
        json={"installation_id": 1001, "setup_action": "update", "state": state},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert missing_code.status_code == 401

    wrong_user = await client.post(
        "/v1/github/installations/callback",
        json={
            "installation_id": 1001,
            "setup_action": "update",
            "state": state,
            "code": "valid_code",
        },
        headers=viewer_headers(email="other@example.com", project_id=OTHER_PROJECT_ID),
    )
    assert wrong_user.status_code == 401

    denied_oauth = await client.post(
        "/v1/github/installations/callback",
        json={
            "installation_id": 1001,
            "setup_action": "update",
            "state": state,
            "code": "other_user_code",
        },
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert denied_oauth.status_code == 403

    replay = await client.post(
        "/v1/github/installations/callback",
        json={
            "installation_id": 1001,
            "setup_action": "update",
            "state": state,
            "code": "valid_code",
        },
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert replay.status_code == 401


async def test_refresh_repositories_persists_suspended_status(client, fake_github):
    await _connect_and_configure(client, repo="acme/agent-repo")
    fake_github.installations[1001]["suspended_at"] = "2026-12-05T00:00:00Z"

    repos_resp = await client.get("/v1/github/repositories", headers=auth_headers())
    assert repos_resp.status_code == 403

    status_resp = await client.get("/v1/github/status", headers=auth_headers())
    assert status_resp.status_code == 200
    assert status_resp.json()["installation"]["status"] == "suspended"


async def test_open_pr_validation_does_not_consume_llm_budget_on_rejected_requests(
    client, fake_github, monkeypatch
):
    await _connect_and_configure(client, repo="acme/agent-repo")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_RATE_LIMIT_PER_HOUR", "1")

    await _seed_classified_failure_run("run-budget-ok", status="ok", classification_status="none")
    await _seed_classified_failure_run(
        "run-budget-unclassified", status="failure", classification_status="none"
    )
    await _seed_classified_failure_run("run-budget-valid-1", assertion_spec=None)
    await _seed_classified_failure_run("run-budget-valid-2", assertion_spec=None)

    async def fake_gen_spec_for_run(run, session, settings, *, generate_fn=None):
        spec = AssertionSpec(
            must_call_tools=["lookup_order"],
            must_not_call_tools=[],
            max_steps=3,
            no_exception=True,
            rationale="r",
            model="m",
        )
        run.diagnosis = {**(run.diagnosis or {}), "assertion_spec": spec.to_dict()}
        await session.commit()
        return spec

    monkeypatch.setattr("app.testgen.generate_assertion_spec_for_run", fake_gen_spec_for_run)

    bad_ep = await client.post(
        "/v1/runs/run-budget-valid-1/open-pr",
        json={"entrypoint": "not-an-entrypoint"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert bad_ep.status_code == 400

    ok_run = await client.post(
        "/v1/runs/run-budget-ok/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert ok_run.status_code == 409

    unclassified = await client.post(
        "/v1/runs/run-budget-unclassified/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert unclassified.status_code == 409

    # Budget of 1 must still be intact for the first valid classified failure
    first_valid = await client.post(
        "/v1/runs/run-budget-valid-1/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert first_valid.status_code == 200

    # Second valid request without persisted spec must now hit the rate limit
    second_valid = await client.post(
        "/v1/runs/run-budget-valid-2/open-pr",
        json={"entrypoint": "my_agent:run"},
        headers=viewer_headers(project_id=TEST_PROJECT_ID),
    )
    assert second_valid.status_code == 429



