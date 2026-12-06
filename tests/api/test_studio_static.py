"""The API serving the built Studio from its own origin (#1350)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import planalign_api.config as api_config
from planalign_api.main import create_app
from planalign_api.sessions import get_session_store
from planalign_api.studio_static import (
    STUDIO_BUILD_COMMAND,
    STUDIO_CSP,
    StudioBuildMissingError,
)
from planalign_api.token_throttle import get_token_throttle

pytestmark = [pytest.mark.fast]

_TOKEN = "test-shared-secret-token"
# TestClient sends Host: testserver, so this is the API's own origin.
_OWN_ORIGIN = "http://testserver"
_INDEX = "<!doctype html><title>Studio</title>"
_SECRET = "outside-the-build"
_LOCKED_CSP = "default-src 'none'; frame-ancestors 'none'"

ClientFactory = Callable[..., TestClient]


@pytest.fixture
def build(tmp_path: Path) -> Path:
    """A small built Studio, with a file next to it that must never be served."""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(_INDEX)
    (dist / "theme-init.js").write_text("// theme")
    (dist / "assets" / "index-abc123.js").write_text("console.log(1)")
    (dist / ".env").write_text(_SECRET)
    (dist / "assets" / ".hidden.js").write_text(_SECRET)
    (tmp_path / "secret.txt").write_text(_SECRET)
    (dist / "escape.txt").symlink_to(tmp_path / "secret.txt")
    return dist


@pytest.fixture
def studio_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: Path):
    def _create(api_token: str | None = None, *, docs: bool = False) -> TestClient:
        get_session_store().clear()
        get_token_throttle().clear()
        monkeypatch.delenv("PLANALIGN_API_TOKEN", raising=False)
        monkeypatch.delenv("PLANALIGN_API_HOST", raising=False)
        monkeypatch.setenv("PLANALIGN_API_DOCS_ENABLED", "true" if docs else "false")
        if api_token is not None:
            monkeypatch.setenv("PLANALIGN_API_TOKEN", api_token)
        settings = api_config.APISettings(
            workspaces_root=tmp_path / "workspaces", studio_dir=build
        )
        monkeypatch.setattr(api_config, "settings", settings)
        return TestClient(create_app())

    return _create


@pytest.mark.parametrize("path", ["/", "/w/ws-1/scenarios", "/index.html"])
def test_serves_index_for_root_and_client_routes(studio_client, path) -> None:
    response = studio_client().get(path)

    assert response.status_code == 200
    assert response.text == _INDEX
    assert response.headers["cache-control"] == "no-cache"


def test_studio_pages_get_the_studio_policy_and_headers(studio_client) -> None:
    headers = studio_client().get("/").headers

    assert headers["content-security-policy"] == STUDIO_CSP
    assert "unsafe-inline" not in STUDIO_CSP
    assert "frame-ancestors 'none'" in STUDIO_CSP
    assert headers["x-frame-options"] == "DENY"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "no-referrer"


def test_api_responses_keep_the_locked_down_policy(studio_client) -> None:
    response = studio_client().get("/api/health")

    assert response.headers["content-security-policy"] == _LOCKED_CSP


@pytest.mark.parametrize(
    ("path", "cache_control"),
    [
        ("/assets/index-abc123.js", "public, max-age=31536000, immutable"),
        ("/theme-init.js", "no-cache"),
    ],
    ids=["hashed-asset", "unhashed-file"],
)
def test_cache_headers(studio_client, path, cache_control) -> None:
    response = studio_client().get(path)

    assert response.status_code == 200
    assert response.headers["cache-control"] == cache_control


def test_head_request_serves_headers_only(studio_client) -> None:
    response = studio_client().head("/")

    assert response.status_code == 200
    assert response.content == b""


def test_missing_asset_is_404_not_the_app_shell(studio_client) -> None:
    response = studio_client().get("/assets/missing-000.js")

    assert response.status_code == 404
    assert _INDEX not in response.text


@pytest.mark.parametrize(
    "path",
    ["/api", "/api/not-a-route", "/ws", "/ws/not-a-route"],
    ids=["api-root", "api-unknown", "ws-root", "ws-unknown"],
)
def test_api_and_ws_paths_are_not_shadowed(studio_client, path) -> None:
    response = studio_client().get(path)

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}


def test_api_routes_still_answer(studio_client) -> None:
    response = studio_client().get("/api/health")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")


def test_writes_to_studio_paths_are_not_served(studio_client) -> None:
    response = studio_client().post("/", headers={"Origin": _OWN_ORIGIN})

    assert response.status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        "/.env",
        "/assets/.hidden.js",
        "/%2e%2e/secret.txt",
        "/assets/%2e%2e/%2e%2e/secret.txt",
        "/..%5csecret.txt",
    ],
    ids=["dotfile", "nested-dotfile", "encoded-parent", "nested-parent", "backslash"],
)
def test_dotfiles_and_parent_paths_are_refused(studio_client, path) -> None:
    response = studio_client().get(path)

    assert response.status_code == 404
    assert _SECRET not in response.text


def test_symlink_out_of_the_build_is_not_served(studio_client) -> None:
    response = studio_client().get("/escape.txt")

    assert _SECRET not in response.text


def test_without_studio_dir_nothing_is_served(client_factory) -> None:
    assert client_factory(None).get("/").status_code == 404


def test_missing_build_fails_at_startup_naming_the_command(
    tmp_path, monkeypatch
) -> None:
    settings = api_config.APISettings(
        workspaces_root=tmp_path / "workspaces", studio_dir=tmp_path / "no-build"
    )
    monkeypatch.setattr(api_config, "settings", settings)

    with pytest.raises(StudioBuildMissingError, match="npm run build") as exc_info:
        create_app()
    assert STUDIO_BUILD_COMMAND in str(exc_info.value)


# ==================== Token gate, same origin ====================


def test_sign_in_page_loads_without_a_session(studio_client) -> None:
    client = studio_client(_TOKEN)

    assert client.get("/").text == _INDEX
    assert client.get("/api/auth/session").json() == {
        "auth_required": True,
        "authenticated": False,
    }
    assert client.get("/api/workspaces").status_code == 401


def test_same_origin_sign_in_opens_the_api(studio_client) -> None:
    client = studio_client(_TOKEN)

    signed_in = client.post(
        "/api/auth/session", json={"token": _TOKEN}, headers={"Origin": _OWN_ORIGIN}
    )

    assert signed_in.status_code == 204
    assert client.get("/api/workspaces").status_code == 200


def test_other_origins_still_cannot_sign_in(studio_client) -> None:
    response = studio_client(_TOKEN).post(
        "/api/auth/session",
        json={"token": _TOKEN},
        headers={"Origin": "http://other.example"},
    )

    assert response.status_code == 403


def test_same_origin_websocket_connects(studio_client) -> None:
    client = studio_client(_TOKEN)
    client.post(
        "/api/auth/session", json={"token": _TOKEN}, headers={"Origin": _OWN_ORIGIN}
    )

    with client.websocket_connect(
        "/ws/batch/batch-1", headers={"Origin": _OWN_ORIGIN}
    ) as socket:
        assert socket.receive_json()["event"] == "snapshot"


@pytest.mark.parametrize(
    "origin",
    ["http://other.example", "https://testserver", "null"],
    ids=["other-host", "other-scheme", "null"],
)
def test_other_origin_websocket_is_refused(studio_client, origin) -> None:
    client = studio_client()

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            "/ws/batch/batch-1", headers={"Origin": origin}
        ) as socket:
            socket.receive_json()


def test_docs_keep_their_policy_next_to_studio(studio_client) -> None:
    client = studio_client(docs=True)

    docs = client.get("/api/docs")

    assert docs.status_code == 200
    assert docs.headers["content-security-policy"] != STUDIO_CSP
    assert "cdn.jsdelivr.net" in docs.headers["content-security-policy"]
