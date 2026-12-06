"""The API serving the built Studio from its own origin (#1350)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import os

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import planalign_api.config as api_config
from planalign_api.main import create_app
from planalign_api.sessions import get_session_store
from planalign_api.studio_static import (
    STUDIO_BUILD_COMMAND,
    STUDIO_CSP,
    StudioBuildError,
    require_studio_build,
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
    def _create(
        api_token: str | None = None, *, docs: bool = False, **env: str
    ) -> TestClient:
        get_session_store().clear()
        get_token_throttle().clear()
        monkeypatch.delenv("PLANALIGN_API_TOKEN", raising=False)
        monkeypatch.delenv("PLANALIGN_API_HOST", raising=False)
        monkeypatch.delenv("PLANALIGN_API_COOKIE_SECURE", raising=False)
        monkeypatch.setenv("PLANALIGN_API_DOCS_ENABLED", "true" if docs else "false")
        for name, value in env.items():
            monkeypatch.setenv(name, value)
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
    assert response.headers["content-length"] == str(len(_INDEX))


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


@pytest.mark.parametrize(
    "path",
    ["/escape.txt", "/assets/escape.js", "/to-dotfile.txt", "/loop.txt", "/assets"],
    ids=["root-escape", "assets-escape", "to-dotfile", "symlink-loop", "directory"],
)
def test_existing_but_refused_entries_are_404(studio_client, build, path) -> None:
    (build / "assets" / "escape.js").symlink_to(build.parent / "secret.txt")
    (build / "to-dotfile.txt").symlink_to(build / ".env")
    (build / "loop.txt").symlink_to(build / "loop.txt")

    response = studio_client().get(path)

    assert response.status_code == 404
    assert _SECRET not in response.text
    assert response.headers["content-security-policy"] == _LOCKED_CSP


@pytest.mark.parametrize(
    "path",
    ["/" + "a" * 300, "/" + "/".join(["abcdefgh"] * 600)],
    ids=["long-segment", "long-path"],
)
def test_overlong_paths_are_404_not_500(studio_client, path) -> None:
    response = studio_client().get(path)

    assert response.status_code == 404
    assert response.headers["x-content-type-options"] == "nosniff"


def test_missing_index_during_a_rebuild_is_503(studio_client, build) -> None:
    client = studio_client()
    (build / "index.html").unlink()

    response = client.get("/w/ws-1")

    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["retry-after"] == "5"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == _LOCKED_CSP
    assert str(build) not in response.text and "index.html" not in response.text
    assert client.head("/").status_code == 503


def test_index_swapped_for_an_outside_symlink_is_not_served(studio_client, build):
    client = studio_client()
    (build / "index.html").unlink()
    (build / "index.html").symlink_to(build.parent / "secret.txt")

    assert client.get("/").status_code == 503
    assert client.get("/index.html").status_code == 404
    assert _SECRET not in client.get("/").text


# ==================== Conditional requests ====================


@pytest.mark.parametrize(
    ("path", "cache_control"),
    [
        ("/", "no-cache"),
        ("/theme-init.js", "no-cache"),
        ("/assets/index-abc123.js", "public, max-age=31536000, immutable"),
    ],
    ids=["index", "unhashed-file", "hashed-asset"],
)
def test_unchanged_files_answer_304(studio_client, path, cache_control) -> None:
    client = studio_client()
    etag = client.get(path).headers["etag"]

    response = client.get(path, headers={"If-None-Match": etag})

    assert response.status_code == 304
    assert response.content == b""
    assert response.headers["etag"] == etag
    assert response.headers["cache-control"] == cache_control
    assert response.headers["content-security-policy"] == STUDIO_CSP
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"


def test_rebuilt_index_with_same_size_and_time_is_not_304(studio_client, build):
    client = studio_client()
    index = build / "index.html"
    times = (index.stat().st_atime, index.stat().st_mtime)
    etag = client.get("/").headers["etag"]
    rebuilt = _INDEX.replace("Studio", "Stud1o")
    index.write_text(rebuilt)
    os.utime(index, times)

    response = client.get("/", headers={"If-None-Match": etag})

    assert response.status_code == 200
    assert response.text == rebuilt


def test_changed_files_answer_200(studio_client) -> None:
    response = studio_client().get("/", headers={"If-None-Match": '"stale-etag"'})

    assert response.status_code == 200
    assert response.text == _INDEX


def test_without_studio_dir_nothing_is_served(client_factory) -> None:
    assert client_factory(None).get("/").status_code == 404


def test_missing_build_fails_at_startup_naming_the_command(
    tmp_path, monkeypatch
) -> None:
    settings = api_config.APISettings(
        workspaces_root=tmp_path / "workspaces", studio_dir=tmp_path / "no-build"
    )
    monkeypatch.setattr(api_config, "settings", settings)

    with pytest.raises(StudioBuildError, match="npm run build") as exc_info:
        create_app()
    assert STUDIO_BUILD_COMMAND in str(exc_info.value)


@pytest.mark.parametrize("marker", ["package.json", "node_modules"])
def test_source_folder_is_refused_as_a_build(build, marker) -> None:
    if marker == "node_modules":
        (build / marker).mkdir()
    else:
        (build / marker).write_text("{}")

    with pytest.raises(StudioBuildError, match="dist"):
        require_studio_build(build)


def test_self_referencing_build_link_is_refused(tmp_path) -> None:
    (tmp_path / "loop").symlink_to(tmp_path / "loop")

    with pytest.raises(StudioBuildError):
        require_studio_build(tmp_path / "loop")


def test_build_with_index_outside_it_is_refused(build) -> None:
    (build / "index.html").unlink()
    (build / "index.html").symlink_to(build.parent / "secret.txt")

    with pytest.raises(StudioBuildError):
        require_studio_build(build)


@pytest.mark.parametrize("value", ["", "   "], ids=["empty", "whitespace"])
def test_blank_studio_dir_is_unset(tmp_path, monkeypatch, value) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("PLANALIGN_API_STUDIO_DIR=/from/dotenv\n")
    monkeypatch.setenv("PLANALIGN_API_STUDIO_DIR", value)

    settings = api_config.APISettings(_env_file=env_file)  # type: ignore[call-arg]

    assert settings.studio_dir is None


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

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            "/ws/batch/batch-1", headers={"Origin": origin}
        ) as socket:
            socket.receive_json()
    assert exc_info.value.code == 1008


# ==================== HTTPS-only sites (PLANALIGN_API_COOKIE_SECURE) ====================


def _https_only(studio_client, cors: str = "") -> TestClient:
    env = {"PLANALIGN_API_COOKIE_SECURE": "true"}
    if cors:
        env["PLANALIGN_API_CORS_ORIGINS"] = cors
    return studio_client(_TOKEN, **env)


def test_https_only_site_refuses_its_plain_http_own_origin(studio_client) -> None:
    client = _https_only(studio_client)

    signed_in = client.post(
        "/api/auth/session", json={"token": _TOKEN}, headers={"Origin": _OWN_ORIGIN}
    )
    assert signed_in.status_code == 403

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            "/ws/batch/batch-1",
            headers={"Origin": _OWN_ORIGIN, "Authorization": f"Bearer {_TOKEN}"},
        ) as socket:
            socket.receive_json()
    assert exc_info.value.code == 1008


def test_https_only_site_accepts_its_listed_https_origin(studio_client) -> None:
    origin = "https://studio.example.com"
    client = _https_only(studio_client, cors=origin)

    signed_in = client.post(
        "/api/auth/session", json={"token": _TOKEN}, headers={"Origin": origin}
    )
    assert signed_in.status_code == 204

    with client.websocket_connect(
        "/ws/batch/batch-1",
        headers={"Origin": origin, "Authorization": f"Bearer {_TOKEN}"},
    ) as socket:
        assert socket.receive_json()["event"] == "snapshot"


def test_own_https_origin_is_still_trusted_on_https_only_sites(studio_client) -> None:
    client = TestClient(_https_only(studio_client).app, base_url="https://testserver")

    signed_in = client.post(
        "/api/auth/session",
        json={"token": _TOKEN},
        headers={"Origin": "https://testserver"},
    )

    assert signed_in.status_code == 204


def test_own_https_origin_over_wss_connects(studio_client) -> None:
    client = studio_client()

    # TestClient joins relative WebSocket paths to ws://, so name wss:// here.
    with client.websocket_connect(
        "wss://testserver/ws/batch/batch-1", headers={"Origin": "https://testserver"}
    ) as socket:
        assert socket.receive_json()["event"] == "snapshot"


# ==================== Behind a trusted TLS proxy ====================

_PROXIED_HTTPS = {"X-Forwarded-Proto": "https"}


def _from(client: TestClient, peer: str) -> TestClient:
    return TestClient(client.app, client=(peer, 50000))


def test_trusted_https_proxy_refuses_the_plain_http_own_origin(studio_client):
    proxied = _from(
        studio_client(_TOKEN, PLANALIGN_API_CORS_ORIGINS="https://testserver"),
        "127.0.0.1",
    )

    signed_in = proxied.post(
        "/api/auth/session",
        json={"token": _TOKEN},
        headers={"Origin": _OWN_ORIGIN, **_PROXIED_HTTPS},
    )
    assert signed_in.status_code == 403

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with proxied.websocket_connect(
            "/ws/batch/batch-1",
            headers={
                "Origin": _OWN_ORIGIN,
                "Authorization": f"Bearer {_TOKEN}",
                **_PROXIED_HTTPS,
            },
        ) as socket:
            socket.receive_json()
    assert exc_info.value.code == 1008


def test_trusted_https_proxy_accepts_the_listed_https_origin(studio_client):
    proxied = _from(
        studio_client(_TOKEN, PLANALIGN_API_CORS_ORIGINS="https://testserver"),
        "127.0.0.1",
    )

    signed_in = proxied.post(
        "/api/auth/session",
        json={"token": _TOKEN},
        headers={"Origin": "https://testserver", **_PROXIED_HTTPS},
    )

    assert signed_in.status_code == 204
    assert "Secure" in signed_in.headers["set-cookie"]


def test_untrusted_forwarded_https_changes_nothing(studio_client) -> None:
    # No new trust in forwarded headers: an untrusted peer's claim is ignored.
    direct = _from(studio_client(_TOKEN), "203.0.113.9")

    signed_in = direct.post(
        "/api/auth/session",
        json={"token": _TOKEN},
        headers={"Origin": _OWN_ORIGIN, **_PROXIED_HTTPS},
    )

    assert signed_in.status_code == 204
    assert "Secure" not in signed_in.headers["set-cookie"]


def test_docs_keep_their_policy_next_to_studio(studio_client) -> None:
    client = studio_client(docs=True)

    docs = client.get("/api/docs")

    assert docs.status_code == 200
    assert docs.headers["content-security-policy"] != STUDIO_CSP
    assert "cdn.jsdelivr.net" in docs.headers["content-security-policy"]
