"""Origin checks on state-changing requests, CORS settings and cookie flags (#1353)."""

from __future__ import annotations

import io
import re
import uuid

import pytest
from fastapi import HTTPException
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.requests import Request
from starlette.routing import Route

import planalign_api.config as api_config
import planalign_api.main as api_main
from planalign_api.auth import (
    DISALLOWED_ORIGIN_DETAIL,
    SAFE_METHODS,
    require_api_token,
)
from planalign_api.models.scenario import ScenarioCreate
from planalign_api.models.workspace import WorkspaceCreate
from planalign_api.services.scenario_read_warning import RUN_CONSISTENCY_HEADERS
from planalign_api.storage.workspace_storage import WorkspaceStorage

pytestmark = [pytest.mark.fast]

_ALLOWED_ORIGIN = "http://localhost:5173"
_FOREIGN_ORIGIN = "http://other.example"
_TEST_TOKEN = "test-shared-secret-token"
_PARAM_PLACEHOLDER = "00000000-0000-4000-8000-000000001353"


def _assert_origin_refused(response) -> None:
    assert response.status_code == 403
    assert response.json()["detail"] == DISALLOWED_ORIGIN_DETAIL
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]


def _import_request(client: TestClient, headers: dict[str, str]):
    return client.post(
        "/api/workspaces/import",
        files={"file": ("w.7z", io.BytesIO(b"not-an-archive"), "application/zip")},
        data={"conflict_resolution": "replace"},
        headers=headers,
    )


# --- No token configured -------------------------------------------------


@pytest.mark.parametrize("origin", [_FOREIGN_ORIGIN, "null"])
def test_no_token_refuses_unsafe_requests_from_disallowed_origin(
    client_factory, origin: str
) -> None:
    client = client_factory(None)
    workspace_id = client.post("/api/workspaces", json={"name": "W"}).json()["id"]
    headers = {"Origin": origin}

    _assert_origin_refused(_import_request(client, headers))
    _assert_origin_refused(client.post("/api/sync/disconnect", headers=headers))
    _assert_origin_refused(
        client.delete(f"/api/workspaces/{workspace_id}", headers=headers)
    )
    _assert_origin_refused(
        client.post("/api/auth/session", json={"token": "x"}, headers=headers)
    )
    assert client.get(f"/api/workspaces/{workspace_id}").status_code == 200


def test_no_token_refuses_cross_site_fetch_without_origin(client_factory) -> None:
    client = client_factory(None)

    _assert_origin_refused(
        client.post("/api/sync/disconnect", headers={"Sec-Fetch-Site": "cross-site"})
    )
    same_origin = client.post(
        "/api/workspaces",
        json={"name": "Same"},
        headers={"Sec-Fetch-Site": "same-origin"},
    )
    assert same_origin.status_code == 201


@pytest.mark.parametrize("origin", [_ALLOWED_ORIGIN, "http://127.0.0.1:5173", None])
def test_no_token_allows_unsafe_requests_from_allowed_or_missing_origin(
    client_factory, origin: str | None
) -> None:
    client = client_factory(None)
    headers = {"Origin": origin} if origin else {}

    created = client.post("/api/workspaces", json={"name": "W"}, headers=headers)
    assert created.status_code == 201
    deleted = client.delete(f"/api/workspaces/{created.json()['id']}", headers=headers)
    assert deleted.status_code in {200, 204}
    assert _import_request(client, headers).status_code != 403


def test_get_from_disallowed_origin_still_answers_without_cors_grant(
    client_factory,
) -> None:
    client = client_factory(None)

    response = client.get("/api/workspaces", headers={"Origin": _FOREIGN_ORIGIN})

    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers


# --- Token configured ----------------------------------------------------


def test_header_token_request_with_foreign_origin_is_allowed(client_factory) -> None:
    client = client_factory(_TEST_TOKEN)

    for auth in (
        {"Authorization": f"Bearer {_TEST_TOKEN}"},
        {"X-API-Token": _TEST_TOKEN},
    ):
        response = client.post(
            "/api/workspaces",
            json={"name": "W"},
            headers={**auth, "Origin": _FOREIGN_ORIGIN},
        )
        assert response.status_code == 201


def test_wrong_header_token_with_foreign_origin_is_refused(client_factory) -> None:
    client = client_factory(_TEST_TOKEN)

    response = client.post(
        "/api/workspaces",
        json={"name": "W"},
        headers={
            "Authorization": "Bearer wrong-token-value-xx",
            "Origin": _FOREIGN_ORIGIN,
        },
    )

    _assert_origin_refused(response)


# --- Every route is covered ---------------------------------------------


def _unsafe_routes() -> list[tuple[str, str]]:
    app = api_main.create_app()
    pairs = {
        (route.path, method)
        for route in iter_route_contexts(app.routes)
        if isinstance(route.original_route, Route) and route.methods
        for method in route.methods - SAFE_METHODS
    }
    return sorted(pairs)


def test_unsafe_route_enumeration_is_nonempty() -> None:
    routes = _unsafe_routes()
    assert len(routes) >= 40
    assert ("/api/auth/session", "POST") in routes
    assert ("/api/workspaces/import", "POST") in routes


@pytest.mark.parametrize(("path", "method"), _unsafe_routes())
def test_every_unsafe_route_refuses_disallowed_origin(
    client_factory, path: str, method: str
) -> None:
    client = client_factory(None, raise_server_exceptions=False)
    url = re.sub(r"{[^}]+}", _PARAM_PLACEHOLDER, path)

    _assert_origin_refused(
        client.request(method, url, headers={"Origin": _FOREIGN_ORIGIN})
    )


# --- CORS settings -------------------------------------------------------


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "0.0.0.0"])
@pytest.mark.parametrize("origins", [["*"], ["http://localhost:5173", "*"]])
def test_wildcard_cors_origin_is_rejected_on_any_host(
    monkeypatch, host: str, origins: list[str]
) -> None:
    monkeypatch.delenv("PLANALIGN_API_TOKEN", raising=False)

    with pytest.raises(ValidationError, match="PLANALIGN_API_CORS_ORIGINS"):
        api_config.APISettings(host=host, cors_origins=origins)


def test_default_cors_origins_cover_localhost_and_loopback_ip(monkeypatch) -> None:
    monkeypatch.delenv("PLANALIGN_API_CORS_ORIGINS", raising=False)
    origins = api_config.APISettings().cors_origins
    assert {"http://localhost:5173", "http://127.0.0.1:5173"} <= set(origins)


# --- Session cookie Secure flag -----------------------------------------


def _sign_in(client: TestClient, peer: str, headers: dict[str, str] | None = None):
    peer_client = TestClient(client.app, client=(peer, 50000))
    return peer_client.post(
        "/api/auth/session",
        json={"token": _TEST_TOKEN},
        headers={"Origin": _ALLOWED_ORIGIN, **(headers or {})},
    )


@pytest.mark.parametrize(("setting", "expected"), [("true", True), ("false", False)])
def test_cookie_secure_setting_overrides_detection(
    client_factory, monkeypatch, setting: str, expected: bool
) -> None:
    monkeypatch.setenv("PLANALIGN_API_COOKIE_SECURE", setting)
    client = client_factory(_TEST_TOKEN)

    plain = _sign_in(client, "127.0.0.1")
    proxied = _sign_in(client, "127.0.0.1", {"X-Forwarded-Proto": "https"})

    for response in (plain, proxied):
        assert response.status_code == 204
        assert ("Secure" in response.headers["set-cookie"]) is expected
    signed_out = TestClient(client.app).delete(
        "/api/auth/session", headers={"Origin": _ALLOWED_ORIGIN}
    )
    assert ("Secure" in signed_out.headers["set-cookie"]) is expected


@pytest.mark.parametrize(
    ("peer", "proxies", "forwarded", "expected"),
    [
        ("127.0.0.1", "", "https", True),
        ("::1", "", "https", True),
        ("203.0.113.9", "", "https", False),
        ("testclient", "", "https", False),
        ("10.1.2.3", "10.0.0.0/8", "https", True),
        ("10.1.2.3", "10.9.9.9", "https", False),
        ("127.0.0.1", "", "https, http", False),
        ("127.0.0.1", "", "http, https", True),
    ],
)
def test_forwarded_proto_trusted_only_from_trusted_proxies(
    client_factory, monkeypatch, peer, proxies, forwarded, expected
) -> None:
    monkeypatch.delenv("PLANALIGN_API_COOKIE_SECURE", raising=False)
    monkeypatch.setenv("PLANALIGN_API_TRUSTED_PROXIES", proxies)
    client = client_factory(_TEST_TOKEN)

    response = _sign_in(client, peer, {"X-Forwarded-Proto": forwarded})

    assert response.status_code == 204
    assert ("Secure" in response.headers["set-cookie"]) is expected


def test_invalid_trusted_proxy_entry_fails_validation(monkeypatch) -> None:
    monkeypatch.setenv("PLANALIGN_API_TRUSTED_PROXIES", "10.0.0.0/8,proxy.example")
    with pytest.raises(ValidationError, match="PLANALIGN_API_TRUSTED_PROXIES"):
        api_config.APISettings()


# --- Scenario read headers ----------------------------------------------


def _running_scenario(tmp_path) -> tuple[str, str]:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    workspace = storage.create_workspace(WorkspaceCreate(name="W"), {})
    scenario = storage.create_scenario(workspace.id, ScenarioCreate(name="S"))
    assert scenario is not None
    storage.update_scenario_status(
        workspace.id, scenario.id, "running", str(uuid.uuid4())
    )
    return workspace.id, scenario.id


@pytest.fixture
def header_builder_calls(monkeypatch) -> list[object]:
    calls: list[object] = []
    real = api_main.build_scenario_read_headers

    def _spy(storage, refs):
        calls.append(refs)
        return real(storage, refs)

    monkeypatch.setattr(api_main, "build_scenario_read_headers", _spy)
    return calls


def _no_run_headers(response) -> bool:
    return not any(name in response.headers for name in RUN_CONSISTENCY_HEADERS)


def test_unauthenticated_and_missing_reads_get_no_run_headers(
    tmp_path, client_factory, header_builder_calls
) -> None:
    workspace_id, scenario_id = _running_scenario(tmp_path)
    client = client_factory(_TEST_TOKEN)
    base = f"/api/workspaces/{workspace_id}/scenarios"

    unauthenticated = client.get(f"{base}/{scenario_id}")
    missing = client.get(f"{base}/{uuid.uuid4()}", headers={"X-API-Token": _TEST_TOKEN})

    assert unauthenticated.status_code == 401
    assert missing.status_code == 404
    assert _no_run_headers(unauthenticated) and _no_run_headers(missing)
    assert header_builder_calls == []


def test_forbidden_read_gets_no_run_headers(
    tmp_path, client_factory, header_builder_calls
) -> None:
    workspace_id, scenario_id = _running_scenario(tmp_path)
    client = client_factory(None)

    def _forbid() -> None:
        raise HTTPException(status_code=403, detail="no")

    client.app.dependency_overrides[require_api_token] = _forbid
    response = client.get(f"/api/workspaces/{workspace_id}/scenarios/{scenario_id}")

    assert response.status_code == 403
    assert _no_run_headers(response)
    assert header_builder_calls == []


def test_successful_read_still_gets_run_headers(
    tmp_path, client_factory, header_builder_calls
) -> None:
    workspace_id, scenario_id = _running_scenario(tmp_path)
    client = client_factory(_TEST_TOKEN)

    response = client.get(
        f"/api/workspaces/{workspace_id}/scenarios/{scenario_id}",
        headers={"X-API-Token": _TEST_TOKEN},
    )

    assert response.status_code == 200
    assert response.headers["X-PlanAlign-Run-Warning"] == "run_in_progress"
    assert len(header_builder_calls) == 1


def test_scenario_ids_from_query_are_capped() -> None:
    ids = ",".join(f"s{i}" for i in range(50))
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [],
            "path_params": {},
            "query_string": f"scenario_a=a&scenarios={ids}".encode(),
        }
    )

    result = api_main._scenario_ids(request)

    assert len(result) == api_main.MAX_SCENARIO_READ_HEADER_IDS
    assert result[0] == "a"


def test_integrity_failure_keeps_security_and_cors_headers(
    tmp_path, client_factory
) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    workspace = storage.create_workspace(WorkspaceCreate(name="W"), {})
    scenario = storage.create_scenario(workspace.id, ScenarioCreate(name="S"))
    assert scenario is not None
    scenario_path = storage._scenario_path(workspace.id, scenario.id)
    (scenario_path / "current_result.json").write_text("not-json")
    client = client_factory(None, raise_server_exceptions=False)

    response = client.get(
        f"/api/workspaces/{workspace.id}/scenarios/{scenario.id}",
        headers={"Origin": _ALLOWED_ORIGIN},
    )

    assert response.status_code == 500
    assert response.json()["detail"] == "Current result integrity failure"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["access-control-allow-origin"] == _ALLOWED_ORIGIN
