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


def _create_workspace_request(
    client: TestClient, headers: dict[str, str] | list[tuple[str, str]]
):
    return client.post("/api/workspaces", json={"name": "Refused"}, headers=headers)


# --- No token configured -------------------------------------------------


@pytest.mark.parametrize("origin", [_FOREIGN_ORIGIN, "null"])
def test_no_token_refuses_unsafe_requests_from_disallowed_origin(
    client_factory, origin: str
) -> None:
    client = client_factory(None)
    workspace_id = client.post("/api/workspaces", json={"name": "W"}).json()["id"]
    headers = {"Origin": origin}

    _assert_origin_refused(_import_request(client, headers))
    _assert_origin_refused(_create_workspace_request(client, headers))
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
        _create_workspace_request(client, {"Sec-Fetch-Site": "cross-site"})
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


def _query_request(query: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [],
            "path_params": {},
            "query_string": query.encode(),
        }
    )


def test_scenario_ids_keep_every_id_a_route_accepted() -> None:
    ids = ",".join(f"s{i}" for i in range(7))

    result = api_main._scenario_ids(_query_request(f"baseline=b&scenarios={ids}"))

    assert result == ["b", *(f"s{i}" for i in range(7))]


def test_scenario_ids_stop_at_the_hard_ceiling_with_a_warning(caplog) -> None:
    ceiling = api_main.MAX_SCENARIO_READ_HEADER_IDS
    ids = ",".join(f"s{i}" for i in range(ceiling + 20))

    with caplog.at_level("WARNING"):
        result = api_main._scenario_ids(_query_request(f"scenarios={ids}"))

    assert ceiling >= 50
    assert len(result) == ceiling
    assert "run-consistency headers" in caplog.text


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


def test_non_scenario_route_skips_storage_even_when_degraded(
    tmp_path, monkeypatch
) -> None:
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x")
    monkeypatch.delenv("PLANALIGN_API_TOKEN", raising=False)
    settings = api_config.APISettings(workspaces_root=blocker / "workspaces")
    monkeypatch.setattr(api_config, "settings", settings)
    client = TestClient(api_main.create_app(), raise_server_exceptions=False)

    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json()["healthy"] is False
    assert response.headers["X-Frame-Options"] == "DENY"


def test_storage_failure_on_scenario_read_keeps_security_headers(
    tmp_path, client_factory, monkeypatch
) -> None:
    workspace_id, scenario_id = _running_scenario(tmp_path)
    client = client_factory(None, raise_server_exceptions=False)

    def _broken_storage(root):
        raise OSError("disk unavailable")

    monkeypatch.setattr(api_main, "WorkspaceStorage", _broken_storage)
    response = client.get(f"/api/workspaces/{workspace_id}/scenarios/{scenario_id}")

    assert response.status_code == 500
    assert response.headers["X-Frame-Options"] == "DENY"


# --- Own origin, duplicate headers, Sec-Fetch-Site (review follow-up) ------


def test_request_from_the_apis_own_origin_is_allowed(client_factory) -> None:
    client = client_factory(None)

    response = client.post(
        "/api/workspaces", json={"name": "W"}, headers={"Origin": "http://testserver"}
    )

    assert response.status_code == 201


def test_own_origin_matches_case_and_default_port(client_factory) -> None:
    client = client_factory(None)

    response = client.post(
        "/api/workspaces",
        json={"name": "W"},
        headers={"Origin": "http://testserver", "Host": "TESTSERVER:80"},
    )

    assert response.status_code == 201


def test_foreign_origin_with_matching_spoofed_host_is_refused(client_factory) -> None:
    client = client_factory(None)

    response = client.post(
        "/api/workspaces",
        json={"name": "W"},
        headers={"Origin": "http://evil.example", "Host": "evil.example"},
    )

    assert response.status_code == 400


def test_own_origin_cookie_request_is_allowed(client_factory) -> None:
    client = client_factory(_TEST_TOKEN)
    own = {"Origin": "http://testserver"}
    assert (
        client.post(
            "/api/auth/session", json={"token": _TEST_TOKEN}, headers=own
        ).status_code
        == 204
    )

    response = client.post("/api/workspaces", json={"name": "W"}, headers=own)

    assert response.status_code == 201


@pytest.mark.parametrize(
    "origins",
    [(_ALLOWED_ORIGIN, _FOREIGN_ORIGIN), (_FOREIGN_ORIGIN, _ALLOWED_ORIGIN)],
)
def test_two_origin_headers_are_refused(client_factory, origins) -> None:
    client = client_factory(None)
    headers = [("Origin", origin) for origin in origins]

    _assert_origin_refused(
        client.post("/api/workspaces", json={"name": "W"}, headers=headers)
    )


def test_two_origin_headers_are_refused_on_cookie_requests(client_factory) -> None:
    client = client_factory(_TEST_TOKEN)
    client.post(
        "/api/auth/session",
        json={"token": _TEST_TOKEN},
        headers={"Origin": _ALLOWED_ORIGIN},
    )

    response = client.post(
        "/api/workspaces",
        json={"name": "W"},
        headers=[("Origin", _ALLOWED_ORIGIN), ("Origin", _ALLOWED_ORIGIN)],
    )

    assert response.status_code == 403


@pytest.mark.parametrize(
    "values",
    [
        ["same-site"],
        ["cross-site"],
        ["same-origin", "cross-site"],
        ["  Cross-Site  "],
        ["same-origin, same-site"],
        ["bogus"],
    ],
)
def test_sec_fetch_site_other_than_same_origin_is_refused(
    client_factory, values
) -> None:
    client = client_factory(None)
    headers = [("Sec-Fetch-Site", value) for value in values]

    _assert_origin_refused(_create_workspace_request(client, headers))


@pytest.mark.parametrize("values", [["same-origin"], [" None "], ["same-origin"] * 2])
def test_sec_fetch_site_same_origin_or_none_is_allowed(client_factory, values) -> None:
    client = client_factory(None)
    headers = [("Sec-Fetch-Site", value) for value in values]

    response = client.post("/api/workspaces", json={"name": "W"}, headers=headers)

    assert response.status_code == 201


# --- CORS origin parsing (review follow-up) ---------------------------------


@pytest.mark.parametrize(
    "entry",
    [
        " * ",
        "https://*.example.com",
        "null",
        " NULL ",
        "localhost:5173",
        "ftp://x.example",
        "https://studio.example.com/app",
        "https://user@studio.example.com",
        "https://studio.example.com?x=1",
        "https://studio.example.com:notaport",
    ],
)
def test_invalid_cors_origin_entries_are_rejected(monkeypatch, entry) -> None:
    monkeypatch.delenv("PLANALIGN_API_TOKEN", raising=False)

    with pytest.raises(ValidationError, match="PLANALIGN_API_CORS_ORIGINS"):
        api_config.APISettings(cors_origins=[entry])


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ("https://studio.example.com/", "https://studio.example.com"),
        ("HTTPS://Studio.Example.COM:443", "https://studio.example.com"),
        ("http://studio.example.com:80", "http://studio.example.com"),
        ("http://studio.example.com:8080", "http://studio.example.com:8080"),
        (" http://[::1]:5173 ", "http://[::1]:5173"),
    ],
)
def test_cors_origin_entries_are_normalised(monkeypatch, entry, expected) -> None:
    monkeypatch.delenv("PLANALIGN_API_TOKEN", raising=False)

    assert api_config.APISettings(cors_origins=[entry]).cors_origins == [expected]


@pytest.mark.parametrize(
    "raw",
    [
        "http://a.example:5173, https://b.example/",
        '["http://a.example:5173", "https://b.example"]',
    ],
)
def test_cors_origins_env_accepts_comma_list_or_json(monkeypatch, raw) -> None:
    monkeypatch.delenv("PLANALIGN_API_TOKEN", raising=False)
    monkeypatch.setenv("PLANALIGN_API_CORS_ORIGINS", raw)

    assert api_config.APISettings().cors_origins == [
        "http://a.example:5173",
        "https://b.example",
    ]


def test_bracketed_ipv6_host_is_not_mistaken_for_json(monkeypatch) -> None:
    monkeypatch.setenv("PLANALIGN_API_ALLOWED_HOSTS", "[::1],localhost")

    assert api_config.APISettings().allowed_hosts == ["[::1]", "localhost"]


def test_trusted_proxies_env_accepts_json_list(monkeypatch) -> None:
    monkeypatch.setenv("PLANALIGN_API_TRUSTED_PROXIES", '["10.0.0.1", "10.2.0.0/16"]')

    assert api_config.APISettings().trusted_proxies == ["10.0.0.1", "10.2.0.0/16"]


def test_blank_cookie_secure_means_unset(monkeypatch) -> None:
    monkeypatch.setenv("PLANALIGN_API_COOKIE_SECURE", "")

    assert api_config.APISettings().cookie_secure is None


@pytest.mark.parametrize(
    ("peer", "proxies", "expected"),
    [
        ("::ffff:10.1.2.3", "10.1.2.3", True),
        ("10.1.2.3", "::ffff:10.1.2.3", True),
        ("10.1.2.3", "::ffff:10.1.0.0/112", True),
        ("10.9.2.3", "::ffff:10.1.0.0/112", False),
    ],
)
def test_trusted_proxy_unwraps_ipv4_mapped_addresses(
    monkeypatch, peer, proxies, expected
) -> None:
    monkeypatch.setenv("PLANALIGN_API_TRUSTED_PROXIES", proxies)

    assert api_config.APISettings().is_trusted_proxy(peer) is expected


def test_forwarded_proto_is_case_insensitive(client_factory, monkeypatch) -> None:
    monkeypatch.delenv("PLANALIGN_API_COOKIE_SECURE", raising=False)
    client = client_factory(_TEST_TOKEN)

    response = _sign_in(client, "127.0.0.1", {"X-Forwarded-Proto": "HTTP, HTTPS "})

    assert "Secure" in response.headers["set-cookie"]


def test_untrusted_forwarded_https_warns_once(
    client_factory, monkeypatch, caplog
) -> None:
    import planalign_api.routers.auth as auth_routes

    monkeypatch.delenv("PLANALIGN_API_COOKIE_SECURE", raising=False)
    monkeypatch.setattr(auth_routes, "_warned_untrusted_forwarded_proto", False)
    client = client_factory(_TEST_TOKEN)

    with caplog.at_level("WARNING"):
        for _ in range(2):
            response = _sign_in(client, "203.0.113.9", {"X-Forwarded-Proto": "https"})
            assert "Secure" not in response.headers["set-cookie"]

    warnings = [
        r for r in caplog.records if "PLANALIGN_API_TRUSTED_PROXIES" in r.message
    ]
    assert len(warnings) == 1
    assert "PLANALIGN_API_COOKIE_SECURE" in warnings[0].message
