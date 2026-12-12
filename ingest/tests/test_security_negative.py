"""Negative security tests for the ingest API (issue #137).

Covers: missing/invalid credentials on every authenticated route, header
spoofing, cross-tenant access, IDOR on ids, and malformed/oversized bodies.
Uses the two seeded projects from conftest (TEST_* and OTHER_*).
"""

from __future__ import annotations

import hashlib
import re

import pytest
from fastapi.routing import APIRoute

from app.main import app

from .conftest import (
    OTHER_PROJECT_ID,
    OWNER_EMAIL,
    TEST_PROJECT_ID,
    VIEWER_TOKEN,
    auth_headers,
    viewer_headers,
)

pytestmark = pytest.mark.asyncio

OUTSIDER_EMAIL = "other@example.com"  # owner of OTHER_PROJECT_ID only
DENIED = (401, 403)
NOT_VISIBLE = (403, 404)

PROJECT_AUTH = {"get_current_project"}
VIEWER_AUTH = {"get_viewer_user", "require_viewer_service"}


def _dependency_names(dependant) -> set:
    names, stack = set(), [dependant]
    while stack:
        d = stack.pop()
        if d.call is not None:
            names.add(getattr(d.call, "__name__", ""))
        stack.extend(d.dependencies)
    return names


def _routes(auth_names: set) -> list:
    found = []
    for r in app.routes:
        if not isinstance(r, APIRoute) or not r.path.startswith("/v1"):
            continue
        if _dependency_names(r.dependant) & auth_names:
            for method in sorted(r.methods - {"HEAD", "OPTIONS"}):
                found.append((method, r.path))
    return found


def _url(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


def _ids(routes: list) -> list:
    return [f"{m} {p}" for m, p in routes]


PROJECT_ROUTES = _routes(PROJECT_AUTH)
VIEWER_ROUTES = _routes(VIEWER_AUTH)
ALL_ROUTES = sorted(set(PROJECT_ROUTES) | set(VIEWER_ROUTES))
VIEWER_ONLY_ROUTES = sorted(set(VIEWER_ROUTES) - set(PROJECT_ROUTES))


async def _send(client, method: str, path: str, headers: dict | None = None):
    return await client.request(method, _url(path), headers=headers or {}, json={})


# --- authentication required everywhere -----------------------------------


@pytest.mark.parametrize("method,path", ALL_ROUTES, ids=_ids(ALL_ROUTES))
async def test_no_credentials_rejected(client, method, path):
    resp = await _send(client, method, path)
    assert resp.status_code in DENIED, f"{method} {path} -> {resp.status_code}"


@pytest.mark.parametrize("method,path", PROJECT_ROUTES, ids=_ids(PROJECT_ROUTES))
async def test_wrong_api_key_rejected(client, method, path):
    resp = await _send(client, method, path, {"Authorization": "Bearer not-a-real-key"})
    assert resp.status_code in DENIED, f"{method} {path} -> {resp.status_code}"


# --- header spoofing -------------------------------------------------------


@pytest.mark.parametrize("method,path", VIEWER_ONLY_ROUTES, ids=_ids(VIEWER_ONLY_ROUTES))
async def test_api_key_plus_spoofed_viewer_header_is_rejected(client, method, path):
    headers = {**auth_headers(), "X-Viewer-Email": OWNER_EMAIL, "X-Project-Id": TEST_PROJECT_ID}
    resp = await _send(client, method, path, headers)
    assert resp.status_code in DENIED, f"{method} {path} -> {resp.status_code}"


async def test_viewer_headers_without_service_token_are_ignored(client):
    headers = {"X-Viewer-Email": OWNER_EMAIL, "X-Project-Id": TEST_PROJECT_ID}
    resp = await client.get("/v1/runs", headers=headers)
    assert resp.status_code in DENIED


async def test_viewer_token_without_identity_headers_is_rejected(client):
    resp = await client.get("/v1/runs", headers={"Authorization": f"Bearer {VIEWER_TOKEN}"})
    assert resp.status_code == 400


# --- cross-tenant access via the viewer path -------------------------------

READ_ROUTES = [
    "/v1/runs",
    "/v1/agents",
    "/v1/incidents",
    "/v1/regression-cases",
    "/v1/model-runs",
    "/v1/usage/costs",
]


@pytest.mark.parametrize("path", READ_ROUTES)
async def test_non_member_viewer_cannot_read_project(client, path):
    headers = viewer_headers(OUTSIDER_EMAIL, TEST_PROJECT_ID)
    resp = await client.get(path, headers=headers)
    assert resp.status_code in NOT_VISIBLE, f"{path} -> {resp.status_code}"


async def test_viewer_unknown_project_is_not_found(client):
    resp = await client.get("/v1/runs", headers=viewer_headers(OWNER_EMAIL, "no-such-project"))
    assert resp.status_code in NOT_VISIBLE


async def test_account_project_list_is_scoped_to_user(client):
    mine = await client.get("/v1/account/projects", headers=viewer_headers(OWNER_EMAIL))
    theirs = await client.get("/v1/account/projects", headers=viewer_headers(OUTSIDER_EMAIL))
    assert mine.status_code == 200 and theirs.status_code == 200
    assert TEST_PROJECT_ID in mine.text
    assert TEST_PROJECT_ID not in theirs.text


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", f"/v1/account/projects/{TEST_PROJECT_ID}/rotate-key"),
        ("GET", f"/v1/account/projects/{TEST_PROJECT_ID}/members"),
        ("DELETE", f"/v1/account/projects/{TEST_PROJECT_ID}/members/someone@example.com"),
    ],
)
async def test_non_member_cannot_use_account_routes(client, method, path):
    resp = await client.request(method, path, headers=viewer_headers(OUTSIDER_EMAIL))
    assert resp.status_code in NOT_VISIBLE, f"{method} {path} -> {resp.status_code}"


# --- IDOR: unknown / foreign ids -------------------------------------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/v1/runs/does-not-exist"),
        ("GET", "/v1/regression-cases/does-not-exist"),
        ("GET", "/v1/regression-cases/does-not-exist/generated-test"),
        ("GET", "/v1/incidents/does-not-exist"),
        ("POST", "/v1/incidents/does-not-exist/resolve"),
        ("GET", "/v1/agents/does-not-exist"),
        ("GET", "/v1/tokens/does-not-exist"),
        ("POST", "/v1/tokens/does-not-exist/revoke"),
    ],
)
async def test_unknown_ids_return_404(client, method, path):
    resp = await client.request(method, path, headers=auth_headers())
    assert resp.status_code == 404, f"{method} {path} -> {resp.status_code}"


async def test_blob_is_not_readable_across_projects(client):
    data = b"\x89PNG\r\n\x1a\n" + b"security-test"
    digest = hashlib.sha256(data).hexdigest()
    up = await client.post(
        "/v1/blobs", content=data, headers={**auth_headers(), "Content-Type": "image/png"}
    )
    assert up.status_code == 201, up.text

    owner = await client.get(f"/v1/blobs/{digest}", headers=auth_headers())
    assert owner.status_code == 200

    from .conftest import OTHER_API_KEY

    other = await client.get(f"/v1/blobs/{digest}", headers=auth_headers(OTHER_API_KEY))
    assert other.status_code == 404


# --- body validation -------------------------------------------------------


async def test_span_batch_with_foreign_project_id_is_rejected(client):
    body = {"project_id": OTHER_PROJECT_ID, "spans": []}
    resp = await client.post("/v1/spans", json=body, headers=auth_headers())
    assert resp.status_code != 202
    assert resp.status_code < 500


async def test_malformed_json_is_client_error(client):
    headers = {**auth_headers(), "Content-Type": "application/json"}
    resp = await client.post("/v1/spans", content=b"{not json", headers=headers)
    assert resp.status_code in (400, 422)


async def test_wrong_shape_is_client_error(client):
    resp = await client.post("/v1/spans", json={"spans": "not-a-list"}, headers=auth_headers())
    assert resp.status_code == 422


async def test_oversized_body_is_rejected(client):
    huge = "x" * (20 * 1024 * 1024)
    resp = await client.post("/v1/spans", json={"spans": [huge]}, headers=auth_headers())
    assert resp.status_code in (400, 413, 422)
