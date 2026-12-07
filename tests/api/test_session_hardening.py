"""Session, token-throttle, docs, audit-header and CLI hardening (#1350)."""

from __future__ import annotations

import asyncio
import secrets
import threading
from types import SimpleNamespace
from typing import Any
import uuid

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.requests import Request
from starlette.websockets import WebSocketDisconnect, WebSocketState

import planalign_api.auth as api_auth
import planalign_api.config as api_config
import planalign_api.routers.auth as auth_router_module
import planalign_api.session_sockets as session_sockets
from planalign_api.routers.imports import (
    AUDIT_USER_ID_FALLBACK,
    MAX_AUDIT_USER_ID_LENGTH,
    audit_user_id,
)
from planalign_api.sessions import SessionStore
from planalign_api.token_policy import api_token_problem
from planalign_api.token_throttle import (
    LOCKOUT_SECONDS,
    MAX_FAILED_TOKENS,
    TokenThrottle,
    client_key,
)
from planalign_cli.commands import studio

pytestmark = [pytest.mark.fast]

_ORIGIN = "http://localhost:5173"
_TOKEN = "test-shared-secret-token"
_WRONG = "wrong-token-value-xyz"
_DOCS_PATHS = ["/api/docs", "/api/redoc", "/api/openapi.json"]
_LOCKED_CSP = "default-src 'none'; frame-ancestors 'none'"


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


def _at(client: TestClient, host: str) -> TestClient:
    """Another client on the same app, connecting from ``host``."""
    return TestClient(client.app, client=(host, 50000))


@pytest.fixture
def fast_recheck(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_sockets, "RECHECK_INTERVAL_SECONDS", 0.02)


@pytest.fixture
def throttle_clock(monkeypatch: pytest.MonkeyPatch) -> _FakeClock:
    clock = _FakeClock()
    throttle = TokenThrottle(clock=clock)
    monkeypatch.setattr(api_auth, "get_token_throttle", lambda: throttle)
    return clock


# ==================== WebSockets end with their session ====================


@pytest.mark.parametrize("path", ["/ws/batch/batch-1", "/ws/simulation/run-1"])
def test_sign_out_closes_the_sessions_websockets(client_factory, path) -> None:
    client = client_factory(_TOKEN)
    assert _sign_in(client).status_code == 204

    with client.websocket_connect(path, headers={"Origin": _ORIGIN}) as socket:
        signed_out = client.delete("/api/auth/session", headers={"Origin": _ORIGIN})
        assert signed_out.status_code == 204
        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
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

    with client.websocket_connect(
        "/ws/batch/batch-1", headers={"Origin": _ORIGIN}
    ) as socket:
        socket.receive_json()
        clock.advance(12 * 3600 + 1)
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_text()

    assert closed.value.code == session_sockets.SESSION_ENDED_CLOSE_CODE


def test_token_change_closes_bearer_websockets(
    client_factory, monkeypatch, fast_recheck
) -> None:
    client = client_factory(_TOKEN)

    with client.websocket_connect(
        "/ws/batch/batch-1",
        headers={"Origin": _ORIGIN, "Authorization": f"Bearer {_TOKEN}"},
    ) as socket:
        socket.receive_json()
        monkeypatch.setattr(api_config.settings, "api_token", "rotated-token-value-1")
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_text()

    assert closed.value.code == session_sockets.SESSION_ENDED_CLOSE_CODE


def test_sign_out_just_before_registration_still_closes(
    client_factory, monkeypatch
) -> None:
    client = client_factory(_TOKEN)
    assert _sign_in(client).status_code == 204
    real_session_id = session_sockets.websocket_session_id

    def sign_out_first(websocket: Any) -> str | None:
        session_id = real_session_id(websocket)
        api_auth.get_session_store().revoke(session_id)
        return session_id

    monkeypatch.setattr(session_sockets, "websocket_session_id", sign_out_first)

    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect(
            "/ws/batch/batch-1", headers={"Origin": _ORIGIN}
        ) as socket:
            socket.receive_json()

    assert closed.value.code == session_sockets.SESSION_ENDED_CLOSE_CODE


def test_end_session_skips_watches_whose_loop_closed() -> None:
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()
    live_loop = asyncio.new_event_loop()
    live_event = asyncio.Event()
    dead = session_sockets._SocketWatch(closed_loop, asyncio.Event())
    live = session_sockets._SocketWatch(live_loop, live_event)
    session_sockets._register("sid", dead)
    session_sockets._register("sid", live)
    try:
        session_sockets.end_session_websockets("sid")
        live_loop.run_until_complete(asyncio.sleep(0))
        assert live_event.is_set()
    finally:
        session_sockets._unregister("sid", dead)
        session_sockets._unregister("sid", live)
        live_loop.close()


class _FakeSocket:
    application_state = WebSocketState.CONNECTED

    def __init__(self) -> None:
        self.close_code: int | None = None

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.close_code = code


def test_guard_waits_for_handler_cleanup(monkeypatch) -> None:
    monkeypatch.setattr(
        session_sockets, "get_settings", lambda: SimpleNamespace(api_token=_TOKEN)
    )
    monkeypatch.setattr(session_sockets, "websocket_session_id", lambda _: "sid")
    monkeypatch.setattr(session_sockets, "is_websocket_authenticated", lambda _: True)
    cleaned: list[bool] = []
    socket = _FakeSocket()

    async def handler() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.append(True)

    async def scenario() -> None:
        task = asyncio.create_task(
            session_sockets.run_while_authenticated(socket, handler())  # type: ignore[arg-type]
        )
        while "sid" not in session_sockets._session_watches:
            await asyncio.sleep(0)
        session_sockets.end_session_websockets("sid")
        await task

    asyncio.run(scenario())

    assert cleaned == [True]
    assert socket.close_code == session_sockets.SESSION_ENDED_CLOSE_CODE
    assert not session_sockets._session_watches


def test_tokenless_mode_runs_handlers_without_a_watch(monkeypatch) -> None:
    monkeypatch.setattr(
        session_sockets, "get_settings", lambda: SimpleNamespace(api_token=None)
    )
    calls: list[str] = []
    socket = _FakeSocket()

    async def handler() -> None:
        calls.append("ran")

    asyncio.run(session_sockets.run_while_authenticated(socket, handler()))  # type: ignore[arg-type]

    assert calls == ["ran"]
    assert socket.close_code is None
    assert not session_sockets._session_watches


def test_tokenless_websocket_still_connects(client_factory) -> None:
    client = client_factory(None)

    with client.websocket_connect(
        "/ws/batch/batch-1", headers={"Origin": _ORIGIN}
    ) as socket:
        assert socket.receive_json()["event"] == "snapshot"


# ==================== Token throttle ====================


def test_throttle_locks_out_after_repeated_failures_then_recovers() -> None:
    clock = _FakeClock()
    throttle = TokenThrottle(clock=clock)

    for _ in range(MAX_FAILED_TOKENS):
        assert throttle.check("198.51.100.7", lambda: False).retry_after is None

    verified: list[bool] = []
    locked = throttle.check("198.51.100.7", lambda: verified.append(True) or True)
    assert locked.retry_after == int(LOCKOUT_SECONDS)
    assert not locked.valid
    assert verified == []  # refused before any comparison
    assert throttle.check("198.51.100.8", lambda: True).valid

    clock.advance(LOCKOUT_SECONDS)
    assert throttle.check("198.51.100.7", lambda: True).valid


def test_throttle_success_and_window_reset_failures() -> None:
    clock = _FakeClock()
    throttle = TokenThrottle(max_failures=3, window_seconds=60, clock=clock)

    for _ in range(2):
        throttle.check("a", lambda: False)
    assert throttle.check("a", lambda: True).valid
    for _ in range(2):
        throttle.check("a", lambda: False)
    clock.advance(61)
    throttle.check("a", lambda: False)
    assert throttle.check("a", lambda: False).retry_after is None


def test_ambiguous_client_is_never_throttled() -> None:
    throttle = TokenThrottle(max_failures=1, clock=_FakeClock())

    for _ in range(5):
        assert throttle.check(None, lambda: False) == throttle.check(
            None, lambda: False
        )
    assert throttle.check(None, lambda: True).valid


def test_parallel_wrong_tokens_cannot_pass_the_limit() -> None:
    throttle = TokenThrottle(clock=_FakeClock())
    for _ in range(MAX_FAILED_TOKENS - 1):
        throttle.check("c", lambda: False)
    barrier = threading.Barrier(20)
    results: list[Any] = []

    def attempt() -> None:
        barrier.wait()
        results.append(throttle.check("c", lambda: False))

    threads = [threading.Thread(target=attempt) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sum(result.retry_after is None for result in results) == 1
    assert sum(result.retry_after is not None for result in results) == 19


def test_eviction_keeps_locked_out_clients() -> None:
    throttle = TokenThrottle(max_failures=2, max_clients=3, clock=_FakeClock())
    throttle.check("victim", lambda: False)
    throttle.check("victim", lambda: False)

    for index in range(10):
        throttle.check(f"new-{index}", lambda: False)

    assert len(throttle._clients) == 3
    assert throttle.check("victim", lambda: True).retry_after is not None


def _request(peer: str | None, forwarded: list[str] | None = None) -> Request:
    headers = [(b"x-forwarded-for", value.encode()) for value in forwarded or []]
    scope: dict[str, Any] = {"type": "http", "headers": headers, "method": "POST"}
    scope["client"] = (peer, 1234) if peer is not None else None
    return Request(scope)


@pytest.mark.parametrize(
    ("peer", "forwarded", "trusted", "expected"),
    [
        ("203.0.113.9", ["198.51.100.1"], [], "203.0.113.9"),
        ("127.0.0.1", ["198.51.100.1, 203.0.113.4"], [], "203.0.113.4"),
        ("127.0.0.1", ["203.0.113.4:51234"], [], "203.0.113.4"),
        ("127.0.0.1", ["[2001:db8::7]:443"], [], "2001:db8::/64"),
        ("127.0.0.1", ["2001:db8::7"], [], "2001:db8::/64"),
        (
            "10.0.0.2",
            ["198.51.100.1, 203.0.113.4, 10.0.0.3"],
            ["10.0.0.2/32", "10.0.0.3/32"],
            "203.0.113.4",
        ),
        ("::ffff:198.51.100.3", [], [], "198.51.100.3"),
        # Cannot be told apart from others: never throttled.
        ("127.0.0.1", [], [], None),
        ("127.0.0.1", ["not-an-ip"], [], None),
        ("127.0.0.1", ["127.0.0.1"], [], None),
        ("10.0.0.2", [], ["10.0.0.2/32"], None),
        ("testclient", [], [], None),
        (None, ["198.51.100.1"], [], None),
    ],
)
def test_client_key_follows_trusted_proxies(
    monkeypatch, peer, forwarded, trusted, expected
) -> None:
    monkeypatch.delenv("PLANALIGN_API_TOKEN", raising=False)
    settings = api_config.APISettings(trusted_proxies=trusted)

    assert client_key(_request(peer, forwarded), settings) == expected


@pytest.mark.parametrize("bind_host", ["192.168.1.20", "[fe80::1]", "fe80::1"])
def test_the_apis_own_bind_address_is_never_throttled(monkeypatch, bind_host) -> None:
    # Studio's Vite dev server reaches a LAN-bound API from this address, and
    # it forwards no client address, so every browser behind it looks alike.
    monkeypatch.delenv("PLANALIGN_API_TOKEN", raising=False)
    settings = api_config.APISettings(host=bind_host)
    peer = bind_host.strip("[]")

    assert client_key(_request(peer, ["198.51.100.1"]), settings) is None
    assert client_key(_request("192.168.1.30"), settings) == "192.168.1.30"


def test_sign_in_locks_out_one_address_only(client_factory, throttle_clock) -> None:
    client = client_factory(_TOKEN)
    noisy = _at(client, "203.0.113.50")

    for _ in range(MAX_FAILED_TOKENS):
        assert _sign_in(noisy, _WRONG).status_code == 401

    locked = _sign_in(noisy)
    assert locked.status_code == 429
    assert locked.headers["Retry-After"] == str(int(LOCKOUT_SECONDS))
    assert "planalign_session" not in locked.headers.get("set-cookie", "")
    assert _sign_in(_at(client, "203.0.113.51")).status_code == 204

    throttle_clock.advance(LOCKOUT_SECONDS)
    assert _sign_in(noisy).status_code == 204


@pytest.mark.parametrize("header", ["Authorization", "X-API-Token"])
def test_header_tokens_share_the_limit(client_factory, throttle_clock, header) -> None:
    client = _at(client_factory(_TOKEN), "203.0.113.60")

    def headers(token: str) -> dict[str, str]:
        return {header: f"Bearer {token}" if header == "Authorization" else token}

    for _ in range(MAX_FAILED_TOKENS):
        assert client.get("/api/workspaces", headers=headers(_WRONG)).status_code == 401

    locked = client.get("/api/workspaces", headers=headers(_TOKEN))
    assert locked.status_code == 429
    assert locked.headers["Retry-After"] == str(int(LOCKOUT_SECONDS))
    assert _sign_in(client).status_code == 429


def test_wrong_token_on_a_write_counts_once(client_factory, throttle_clock) -> None:
    client = _at(client_factory(_TOKEN), "203.0.113.61")
    wrong = {"Authorization": f"Bearer {_WRONG}"}

    for _ in range(MAX_FAILED_TOKENS - 1):
        response = client.post("/api/workspaces", json={"name": "x"}, headers=wrong)
        assert response.status_code == 401

    created = client.post(
        "/api/workspaces",
        json={"name": "ok"},
        headers={"Authorization": f"Bearer {_TOKEN}"},
    )
    assert created.status_code == 201


def test_valid_session_ignores_a_stale_header_token(
    client_factory, throttle_clock
) -> None:
    client = _at(client_factory(_TOKEN), "203.0.113.65")
    assert _sign_in(client).status_code == 204
    stale = {"Authorization": f"Bearer {_WRONG}", "Origin": _ORIGIN}

    for _ in range(MAX_FAILED_TOKENS * 2):
        assert client.get("/api/workspaces", headers=stale).status_code == 200
    created = client.post("/api/workspaces", json={"name": "ok"}, headers=stale)

    assert created.status_code == 201
    assert not api_auth.get_token_throttle()._clients


@pytest.mark.parametrize("method", ["POST", "DELETE"])
def test_one_request_counts_at_most_one_failure(
    client_factory, throttle_clock, method
) -> None:
    client = _at(client_factory(_TOKEN), "203.0.113.66")
    wrong = {"X-API-Token": _WRONG, "Origin": _ORIGIN}

    for _ in range(MAX_FAILED_TOKENS - 1):
        # POST also carries a wrong token in the body: still one failure.
        client.request(
            method, "/api/auth/session", json={"token": _WRONG}, headers=wrong
        )

    assert _sign_in(client).status_code == 204


def test_missing_tokens_and_session_cookies_never_count(
    client_factory, throttle_clock
) -> None:
    client = _at(client_factory(_TOKEN), "203.0.113.62")

    for _ in range(MAX_FAILED_TOKENS * 2):
        assert client.get("/api/workspaces").status_code == 401
    assert _sign_in(client).status_code == 204
    for _ in range(MAX_FAILED_TOKENS * 2):
        assert client.get("/api/workspaces").status_code == 200


def test_locked_out_client_cannot_open_bearer_websockets(
    client_factory, throttle_clock
) -> None:
    client = _at(client_factory(_TOKEN), "203.0.113.63")
    for _ in range(MAX_FAILED_TOKENS):
        _sign_in(client, _WRONG)

    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect(
            "/ws/batch/batch-1",
            headers={"Origin": _ORIGIN, "Authorization": f"Bearer {_TOKEN}"},
        ):
            pass

    assert refused.value.code == 1008


def test_unidentifiable_clients_are_not_throttled(client_factory) -> None:
    # TestClient's peer is "testclient", like a unix-socket peer: no key.
    client = client_factory(_TOKEN)

    for _ in range(MAX_FAILED_TOKENS * 2):
        assert _sign_in(client, _WRONG).status_code == 401
    assert _sign_in(client).status_code == 204


def test_tokenless_sign_in_is_never_throttled(client_factory) -> None:
    client = _at(client_factory(None), "203.0.113.64")

    for _ in range(MAX_FAILED_TOKENS + 5):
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


_TOKEN_MAKERS = {
    "hex-8": lambda: secrets.token_hex(8),
    "hex-32": lambda: secrets.token_hex(32),
    "urlsafe-16": lambda: secrets.token_urlsafe(16),
    "urlsafe-32": lambda: secrets.token_urlsafe(32),
    "uuid4": lambda: str(uuid.uuid4()),
    "test-token": lambda: _TOKEN,
}


@pytest.mark.parametrize("kind", list(_TOKEN_MAKERS))
def test_generated_tokens_are_accepted(kind: str) -> None:
    # Tokens are made inside the test so parallel workers collect the same ids.
    for _ in range(20):
        assert api_token_problem(_TOKEN_MAKERS[kind]()) is None


# ==================== CLI reads the API settings ====================


@pytest.fixture
def clean_api_env(monkeypatch) -> None:
    for name in (
        "PLANALIGN_API_TOKEN",
        "PLANALIGN_API_DOCS_ENABLED",
        "PLANALIGN_API_HOST",
    ):
        monkeypatch.delenv(name, raising=False)


def test_studio_cli_rejects_weak_token_from_env_file(
    clean_api_env, tmp_path, capsys
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("PLANALIGN_API_TOKEN=" + "x" * 20 + "\n")

    with pytest.raises(SystemExit):
        studio._load_api_settings("127.0.0.1", env_file)

    out = capsys.readouterr().out
    assert "too easy to guess" in out
    assert "x" * 20 not in out


@pytest.mark.parametrize(
    ("bind_host", "env_lines", "serves_docs"),
    [
        ("127.0.0.1", [], True),
        ("[::1]", [], True),
        ("0.0.0.0", [], False),
        ("127.0.0.1", [f"PLANALIGN_API_TOKEN={_TOKEN}"], False),
        (
            "0.0.0.0",
            [f"PLANALIGN_API_TOKEN={_TOKEN}", "PLANALIGN_API_DOCS_ENABLED=True"],
            True,
        ),
        (
            "0.0.0.0",
            [f"PLANALIGN_API_TOKEN={_TOKEN}", "PLANALIGN_API_DOCS_ENABLED=on"],
            True,
        ),
    ],
)
def test_studio_cli_docs_rule_matches_the_api(
    clean_api_env, tmp_path, bind_host, env_lines, serves_docs
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("\n".join(env_lines) + "\n")

    settings = studio._load_api_settings(bind_host, env_file)

    assert settings.serves_docs is serves_docs


def test_frontend_env_omits_api_token(monkeypatch) -> None:
    monkeypatch.setenv("PLANALIGN_API_TOKEN", _TOKEN)

    env = studio._frontend_env("127.0.0.1", 8000, "localhost")

    assert "PLANALIGN_API_TOKEN" not in env
    assert env["PLANALIGN_API_PORT"] == "8000"


# ==================== API docs ====================


@pytest.fixture
def docs_env(monkeypatch) -> None:
    monkeypatch.delenv("PLANALIGN_API_DOCS_ENABLED", raising=False)
    monkeypatch.delenv("PLANALIGN_API_HOST", raising=False)


@pytest.mark.parametrize("path", _DOCS_PATHS)
def test_local_tokenless_docs_are_unchanged(client_factory, docs_env, path) -> None:
    local = _at(client_factory(None), "127.0.0.1")

    assert local.get(path).status_code == 200


@pytest.mark.parametrize(
    ("peer", "forwarded"),
    [
        ("203.0.113.9", None),
        ("testclient", None),
        ("127.0.0.1", "198.51.100.4"),
    ],
)
def test_tokenless_docs_need_a_loopback_client(
    client_factory, docs_env, peer, forwarded
) -> None:
    client = _at(client_factory(None), peer)
    headers = {"X-Forwarded-For": forwarded} if forwarded else {}

    for path in _DOCS_PATHS:
        response = client.get(path, headers=headers)
        assert response.status_code == 404
        assert response.headers["Content-Security-Policy"] == _LOCKED_CSP


@pytest.mark.parametrize("path", _DOCS_PATHS)
def test_docs_are_off_when_a_token_is_set(client_factory, docs_env, path) -> None:
    local = _at(client_factory(_TOKEN), "127.0.0.1")

    response = local.get(path, headers={"Authorization": f"Bearer {_TOKEN}"})

    assert response.status_code == 404
    assert response.headers["Content-Security-Policy"] == _LOCKED_CSP


def test_docs_are_off_beyond_loopback_without_a_token(
    client_factory, docs_env, monkeypatch
) -> None:
    monkeypatch.setenv("PLANALIGN_API_HOST", "0.0.0.0")
    monkeypatch.setenv("PLANALIGN_API_ALLOWED_HOSTS", "testserver")
    local = _at(client_factory(None), "127.0.0.1")

    assert local.get("/api/docs").status_code == 404
    assert local.get("/api/openapi.json").status_code == 404


def test_enabled_docs_keep_the_token_and_the_docs_csp(
    client_factory, docs_env, monkeypatch
) -> None:
    monkeypatch.setenv("PLANALIGN_API_DOCS_ENABLED", "true")
    remote = _at(client_factory(_TOKEN), "203.0.113.9")

    assert remote.get("/api/docs").status_code == 401
    response = remote.get("/api/docs", headers={"Authorization": f"Bearer {_TOKEN}"})
    assert response.status_code == 200
    assert "cdn.jsdelivr.net" in response.headers["Content-Security-Policy"]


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
        ("bob\u2028admin", AUDIT_USER_ID_FALLBACK),
        ("bob\u202eadmin", AUDIT_USER_ID_FALLBACK),
        ("u" * (MAX_AUDIT_USER_ID_LENGTH + 1), AUDIT_USER_ID_FALLBACK),
    ],
)
def test_audit_user_id_is_bounded_and_printable(header: str, expected: str) -> None:
    assert audit_user_id(header) == expected


def test_audit_user_id_keeps_a_value_at_the_limit() -> None:
    value = "u" * MAX_AUDIT_USER_ID_LENGTH
    assert audit_user_id(value) == value
