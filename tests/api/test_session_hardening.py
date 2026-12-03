"""Session, sign-in, docs, audit-header and bulk-export hardening (#1350)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import secrets
import tempfile
from types import SimpleNamespace
from typing import Any
import uuid

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

import planalign_api.auth as api_auth
import planalign_api.config as api_config
import planalign_api.routers.auth as auth_router_module
import planalign_api.session_sockets as session_sockets
from planalign_api.routers.imports import (
    AUDIT_USER_ID_FALLBACK,
    MAX_AUDIT_USER_ID_LENGTH,
    audit_user_id,
)
from planalign_api.services import export_service as export_module
from planalign_api.services.export_service import ExportService
from planalign_api.sessions import SessionStore
from planalign_api.sign_in_throttle import (
    LOCKOUT_SECONDS,
    MAX_FAILED_SIGN_INS,
    SignInThrottle,
    client_address,
)
from planalign_api.storage.workspace_storage import WorkspaceStorage
from planalign_api.token_policy import api_token_problem
from planalign_cli.commands import studio

pytestmark = [pytest.mark.fast]

_ORIGIN = "http://localhost:5173"
_TOKEN = "test-shared-secret-token"
_DOCS_PATHS = ["/api/docs", "/api/redoc", "/api/openapi.json"]


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _sign_in(client: TestClient, token: str = _TOKEN) -> Any:
    return client.post(
        "/api/auth/session", json={"token": token}, headers={"Origin": _ORIGIN}
    )


def _open_batch_socket(client: TestClient, **headers: str) -> Any:
    return client.websocket_connect(
        "/ws/batch/batch-1", headers={"Origin": _ORIGIN, **headers}
    )


@pytest.fixture
def fast_recheck(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_sockets, "RECHECK_INTERVAL_SECONDS", 0.02)


# ==================== WebSockets end with their session ====================


def test_sign_out_closes_the_sessions_websockets(client_factory) -> None:
    client = client_factory(_TOKEN)
    assert _sign_in(client).status_code == 204

    with _open_batch_socket(client) as socket:
        assert socket.receive_json()["event"] == "snapshot"
        signed_out = client.delete("/api/auth/session", headers={"Origin": _ORIGIN})
        assert signed_out.status_code == 204
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_text()

    assert closed.value.code == session_sockets.SESSION_ENDED_CLOSE_CODE
    assert not session_sockets._session_watches


def test_session_expiry_closes_websockets(
    client_factory, monkeypatch, fast_recheck
) -> None:
    clock = _FakeClock()
    store = SessionStore(clock=clock)
    monkeypatch.setattr(api_auth, "get_session_store", lambda: store)
    monkeypatch.setattr(auth_router_module, "get_session_store", lambda: store)
    client = client_factory(_TOKEN)
    assert _sign_in(client).status_code == 204

    with _open_batch_socket(client) as socket:
        socket.receive_json()
        clock.advance(12 * 3600 + 1)
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_text()

    assert closed.value.code == session_sockets.SESSION_ENDED_CLOSE_CODE


def test_token_change_closes_bearer_websockets(
    client_factory, monkeypatch, fast_recheck
) -> None:
    client = client_factory(_TOKEN)

    with _open_batch_socket(client, Authorization=f"Bearer {_TOKEN}") as socket:
        socket.receive_json()
        monkeypatch.setattr(api_config.settings, "api_token", "rotated-token-value-1")
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_text()

    assert closed.value.code == session_sockets.SESSION_ENDED_CLOSE_CODE


def test_tokenless_mode_runs_handlers_without_a_watch(monkeypatch) -> None:
    monkeypatch.setattr(
        session_sockets, "get_settings", lambda: SimpleNamespace(api_token=None)
    )
    calls: list[str] = []

    async def handler() -> None:
        calls.append("ran")

    class _Socket:
        async def close(self, **_: object) -> None:  # pragma: no cover - must not run
            raise AssertionError("token-less sockets are never closed by the guard")

    asyncio.run(session_sockets.run_while_authenticated(_Socket(), handler()))  # type: ignore[arg-type]

    assert calls == ["ran"]
    assert not session_sockets._session_watches


def test_tokenless_websocket_still_connects(client_factory, fast_recheck) -> None:
    client = client_factory(None)

    with _open_batch_socket(client) as socket:
        assert socket.receive_json()["event"] == "snapshot"


# ==================== Sign-in throttling ====================


def test_throttle_locks_out_after_repeated_failures_then_recovers() -> None:
    clock = _FakeClock()
    throttle = SignInThrottle(clock=clock)

    for _ in range(MAX_FAILED_SIGN_INS - 1):
        throttle.record_failure("198.51.100.7")
    assert throttle.retry_after("198.51.100.7") is None

    throttle.record_failure("198.51.100.7")
    assert throttle.retry_after("198.51.100.7") == int(LOCKOUT_SECONDS)
    assert throttle.retry_after("198.51.100.8") is None

    clock.advance(LOCKOUT_SECONDS)
    assert throttle.retry_after("198.51.100.7") is None


def test_throttle_success_and_window_reset_failures() -> None:
    clock = _FakeClock()
    throttle = SignInThrottle(max_failures=3, window_seconds=60, clock=clock)

    throttle.record_failure("a")
    throttle.record_failure("a")
    throttle.record_success("a")
    throttle.record_failure("a")
    throttle.record_failure("a")
    assert throttle.retry_after("a") is None

    clock.advance(61)
    throttle.record_failure("a")
    assert throttle.retry_after("a") is None


def test_throttle_memory_is_bounded() -> None:
    throttle = SignInThrottle(max_failures=1, max_clients=3, clock=_FakeClock())

    for index in range(10):
        throttle.record_failure(f"client-{index}")

    assert len(throttle._clients) == 3
    assert throttle.retry_after("client-0") is None
    assert throttle.retry_after("client-9") is not None


def _request(peer: str, forwarded: list[str] | None = None) -> Any:
    headers = [(b"x-forwarded-for", value.encode()) for value in forwarded or []]
    from starlette.requests import Request

    return Request(
        {"type": "http", "headers": headers, "client": (peer, 1234), "method": "POST"}
    )


@pytest.mark.parametrize(
    ("peer", "forwarded", "trusted", "expected"),
    [
        # An untrusted peer's X-Forwarded-For is ignored.
        ("203.0.113.9", ["198.51.100.1"], [], "203.0.113.9"),
        # A loopback proxy (Studio's Vite server) names the browser.
        ("127.0.0.1", ["198.51.100.1, 203.0.113.4"], [], "203.0.113.4"),
        # Trusted hops are skipped right to left, never past an untrusted one.
        (
            "10.0.0.2",
            ["198.51.100.1, 203.0.113.4, 10.0.0.3"],
            ["10.0.0.0/8"],
            "203.0.113.4",
        ),
        ("127.0.0.1", ["not-an-ip"], [], "127.0.0.1"),
        ("::ffff:198.51.100.3", [], [], "198.51.100.3"),
        ("2001:db8::1", [], [], "2001:db8::/64"),
        ("testclient", [], [], "testclient"),
    ],
)
def test_client_address_follows_trusted_proxies(
    monkeypatch, peer: str, forwarded: list[str], trusted: list[str], expected: str
) -> None:
    monkeypatch.delenv("PLANALIGN_API_TOKEN", raising=False)
    settings = api_config.APISettings(trusted_proxies=trusted)

    assert client_address(_request(peer, forwarded), settings) == expected


def test_sign_in_returns_429_with_retry_after_per_address(client_factory) -> None:
    client = client_factory(_TOKEN)
    noisy = TestClient(client.app, client=("203.0.113.50", 5000))
    other = TestClient(client.app, client=("203.0.113.51", 5000))

    for _ in range(MAX_FAILED_SIGN_INS):
        assert _sign_in(noisy, "wrong-token-value-xyz").status_code == 401

    locked = _sign_in(noisy)
    assert locked.status_code == 429
    assert locked.headers["Retry-After"] == str(int(LOCKOUT_SECONDS))
    assert "planalign_session" not in locked.headers.get("set-cookie", "")

    assert _sign_in(other).status_code == 204


def test_tokenless_sign_in_is_never_throttled(client_factory) -> None:
    client = client_factory(None)

    for _ in range(MAX_FAILED_SIGN_INS + 5):
        assert _sign_in(client, "anything").status_code == 204


# ==================== Weak tokens ====================


@pytest.mark.parametrize(
    "weak_token",
    [
        "a" * 16,
        "0" * 32,
        "abababababababab",
        "1212121212121212",
        "abcdabcdabcdabcd",
        "password-password-",
        "00000000-0000-0000-0000-000000000000",
        "aaaabbbbccccdddd",
    ],
)
def test_weak_tokens_fail_startup_without_echoing_them(
    monkeypatch, weak_token: str
) -> None:
    monkeypatch.setenv("PLANALIGN_API_TOKEN", weak_token)

    with pytest.raises(ValidationError) as error:
        api_config.APISettings()

    message = str(error.value)
    assert "too easy to guess" in message
    assert weak_token not in message


@pytest.mark.parametrize(
    "token",
    [
        secrets.token_hex(8),
        secrets.token_hex(32),
        secrets.token_urlsafe(16),
        secrets.token_urlsafe(32),
        str(uuid.uuid4()),
        _TOKEN,
    ],
)
def test_generated_tokens_are_accepted(token: str) -> None:
    assert api_token_problem(token) is None


def test_studio_cli_rejects_weak_token_before_launch(monkeypatch, capsys) -> None:
    monkeypatch.setenv("PLANALIGN_API_TOKEN", "x" * 20)

    with pytest.raises(SystemExit):
        studio._validate_configured_api_token()

    out = capsys.readouterr().out
    assert "too easy to guess" in out
    assert "x" * 20 not in out


# ==================== Frontend child environment ====================


def test_frontend_env_omits_api_token(monkeypatch) -> None:
    monkeypatch.setenv("PLANALIGN_API_TOKEN", _TOKEN)

    env = studio._frontend_env("127.0.0.1", 8000, "localhost")

    assert "PLANALIGN_API_TOKEN" not in env
    assert env["PLANALIGN_API_PORT"] == "8000"


# ==================== API docs ====================


@pytest.mark.parametrize("path", _DOCS_PATHS)
def test_docs_are_off_when_a_token_is_set(client_factory, monkeypatch, path) -> None:
    monkeypatch.delenv("PLANALIGN_API_DOCS_ENABLED", raising=False)
    client = client_factory(_TOKEN)

    response = client.get(path, headers={"Authorization": f"Bearer {_TOKEN}"})

    assert response.status_code == 404
    assert response.headers["Content-Security-Policy"] == (
        "default-src 'none'; frame-ancestors 'none'"
    )


def test_docs_are_off_beyond_loopback_without_a_token(
    client_factory, monkeypatch
) -> None:
    monkeypatch.delenv("PLANALIGN_API_DOCS_ENABLED", raising=False)
    monkeypatch.setenv("PLANALIGN_API_HOST", "0.0.0.0")
    monkeypatch.setenv("PLANALIGN_API_ALLOWED_HOSTS", "testserver")
    client = client_factory(None)

    assert client.get("/api/docs").status_code == 404
    assert client.get("/api/openapi.json").status_code == 404


def test_enabled_docs_keep_the_token_and_the_docs_csp(
    client_factory, monkeypatch
) -> None:
    monkeypatch.setenv("PLANALIGN_API_DOCS_ENABLED", "true")
    client = client_factory(_TOKEN)

    assert client.get("/api/docs").status_code == 401
    response = client.get("/api/docs", headers={"Authorization": f"Bearer {_TOKEN}"})
    assert response.status_code == 200
    assert "cdn.jsdelivr.net" in response.headers["Content-Security-Policy"]


@pytest.mark.parametrize("path", _DOCS_PATHS)
def test_local_tokenless_docs_are_unchanged(client_factory, monkeypatch, path) -> None:
    monkeypatch.delenv("PLANALIGN_API_DOCS_ENABLED", raising=False)
    client = client_factory(None)

    assert client.get(path).status_code == 200


# ==================== X-User-Id ====================


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("system", "system"),
        ("jane.doe@example.com", "jane.doe@example.com"),
        ("  Jane Doe  ", "Jane Doe"),
        ("Zoë", "Zoë"),
        ("", AUDIT_USER_ID_FALLBACK),
        ("bob\nadmin", AUDIT_USER_ID_FALLBACK),
        ("bob\radmin", AUDIT_USER_ID_FALLBACK),
        ("bob\x00", AUDIT_USER_ID_FALLBACK),
        ("bob admin", AUDIT_USER_ID_FALLBACK),
        ("bob‮admin", AUDIT_USER_ID_FALLBACK),
        ("u" * (MAX_AUDIT_USER_ID_LENGTH + 1), AUDIT_USER_ID_FALLBACK),
    ],
)
def test_audit_user_id_is_bounded_and_printable(header: str, expected: str) -> None:
    assert audit_user_id(header) == expected


def test_audit_user_id_keeps_a_value_at_the_limit() -> None:
    value = "u" * MAX_AUDIT_USER_ID_LENGTH
    assert audit_user_id(value) == value


# ==================== Bulk export expiry ====================


def _bulk_export(service: ExportService, workspace_id: str) -> str:
    started = service.start_bulk_export([workspace_id])
    service.execute_bulk_export(started.operation_id, [workspace_id])
    return started.operation_id


@pytest.fixture
def export_setup(tmp_path: Path, monkeypatch) -> tuple[ExportService, str]:
    temp_root = tmp_path / "tmp_bulk"
    temp_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    storage = WorkspaceStorage(tmp_path / "workspaces")
    workspace = storage.create_workspace(
        SimpleNamespace(name="Expiry", description="", base_config={}),  # type: ignore[arg-type]
        {},
    )
    return ExportService(storage), workspace.id


def test_bulk_export_expires_after_an_hour(export_setup) -> None:
    service, workspace_id = export_setup
    operation_id = _bulk_export(service, workspace_id)
    export_dir = service._bulk_export_dirs[operation_id]
    assert service.get_export_archive_path(operation_id, workspace_id) is not None

    service._bulk_export_created_at[operation_id] = datetime.now(
        timezone.utc
    ) - timedelta(seconds=export_module.BULK_EXPORT_MAX_AGE_SECONDS + 1)

    assert service.get_export_archive_path(operation_id, workspace_id) is None
    assert service.get_bulk_export_status(operation_id) is None
    assert not export_dir.exists()


def test_bulk_export_keeps_only_the_newest_operations(
    export_setup, monkeypatch
) -> None:
    monkeypatch.setattr(export_module, "BULK_EXPORT_MAX_RETAINED", 2)
    service, workspace_id = export_setup

    operations = [_bulk_export(service, workspace_id) for _ in range(3)]
    first_dir = service._bulk_export_dirs[operations[0]]
    service.get_bulk_export_status(operations[2])

    assert service.get_bulk_export_status(operations[0]) is None
    assert not first_dir.exists()
    assert service.get_bulk_export_status(operations[1]) is not None
    assert service.get_bulk_export_status(operations[2]) is not None


def test_delete_unknown_bulk_export_is_404(client_factory) -> None:
    client = client_factory(None)

    response = client.delete(
        "/api/workspaces/bulk-export/missing", headers={"Origin": _ORIGIN}
    )

    assert response.status_code == 404
