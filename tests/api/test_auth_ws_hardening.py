"""Auth-failure logs, session-bound tickets and WebSocket limits (#1358)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.types import Message, Scope
from starlette.websockets import WebSocketDisconnect

import planalign_api.auth as api_auth
from planalign_api.services import artifact_tickets
from planalign_api.trusted_hosts import TrustedHostMiddleware
from planalign_api.websocket import manager as ws_manager
from planalign_api.websocket.handlers import simulation_websocket
from planalign_api.websocket_limits import (
    MAX_CLIENT_FRAME_BYTES,
    is_valid_channel_id,
)
from planalign_cli.commands import studio

pytestmark = [pytest.mark.fast]

_ORIGIN = "http://localhost:5173"
_TOKEN = "test-shared-secret-token"
_WRONG = "wrong-token-value-xyz"


def _sign_in(client: TestClient, token: str = _TOKEN) -> Any:
    return client.post(
        "/api/auth/session", json={"token": token}, headers={"Origin": _ORIGIN}
    )


# ==================== Auth-failure logs ====================


def test_wrong_token_is_logged_without_the_token(client_factory, caplog) -> None:
    client = TestClient(client_factory(_TOKEN).app, client=("203.0.113.9", 50000))

    with caplog.at_level(logging.WARNING, logger=api_auth.logger.name):
        assert _sign_in(client, _WRONG).status_code == 401

    (record,) = caplog.records
    message = record.getMessage()
    assert "auth_failure reason=wrong_token client=203.0.113.9" in message
    assert "path='/api/auth/session'" in message
    assert _WRONG not in message


def test_lockout_is_logged_once(client_factory, caplog) -> None:
    client = TestClient(client_factory(_TOKEN).app, client=("203.0.113.9", 50000))

    with caplog.at_level(logging.WARNING, logger=api_auth.logger.name):
        for _ in range(10):
            _sign_in(client, _WRONG)
        assert _sign_in(client, _WRONG).status_code == 429
        assert _sign_in(client, _TOKEN).status_code == 429

    reasons = [record.getMessage().split()[1] for record in caplog.records]
    assert reasons == ["reason=wrong_token"] * 9 + ["reason=wrong_token_locked_out"]


def test_unidentified_client_warnings_are_limited(
    client_factory, caplog, monkeypatch
) -> None:
    monkeypatch.setattr(api_auth, "_last_unidentified_log", float("-inf"))
    client = TestClient(client_factory(_TOKEN).app, client=("127.0.0.1", 50000))

    with caplog.at_level(logging.WARNING, logger=api_auth.logger.name):
        for _ in range(3):
            assert _sign_in(client, _WRONG).status_code == 401

    (record,) = caplog.records
    assert "client=unidentified" in record.getMessage()


def test_simulation_socket_cannot_join_a_batch_channel(client_factory) -> None:
    client = client_factory(None)
    manager = ws_manager.get_connection_manager()

    with client.websocket_connect(
        "/ws/simulation/batch_abc", headers={"Origin": _ORIGIN}
    ):
        assert "batch_abc" not in manager._admitted
        assert "run_batch_abc" in manager._admitted


def test_valid_token_logs_nothing(client_factory, caplog) -> None:
    client = client_factory(_TOKEN)

    with caplog.at_level(logging.WARNING, logger=api_auth.logger.name):
        assert _sign_in(client).status_code == 204

    assert "auth_failure" not in caplog.text


# ==================== Tickets end with their session ====================


def test_sign_out_revokes_the_sessions_tickets(client_factory) -> None:
    client = client_factory(_TOKEN)
    assert _sign_in(client).status_code == 204
    session_id = client.cookies["planalign_session"]
    ticket = artifact_tickets.create_artifact_ticket("s", "a.xlsx", session_id)
    other = artifact_tickets.create_artifact_ticket("s", "a.xlsx", session_id)

    assert artifact_tickets.verify_artifact_ticket(ticket) == ("s", "a.xlsx")
    client.delete("/api/auth/session", headers={"Origin": _ORIGIN})

    assert client.get(f"/api/artifact-download/{other}").status_code == 403


def test_request_session_id_needs_a_valid_session(client_factory) -> None:
    client = client_factory(_TOKEN)
    seen: list[str | None] = []

    @client.app.get("/api/_test/session-id")
    def session_id(request: api_auth.Request) -> dict[str, bool]:
        seen.append(api_auth.request_session_id(request))
        return {"ok": True}

    headers = {"Authorization": f"Bearer {_TOKEN}"}
    client.get("/api/_test/session-id", headers=headers)
    _sign_in(client)
    client.get("/api/_test/session-id")

    assert seen == [None, client.cookies["planalign_session"]]


# ==================== WebSocket limits ====================


@pytest.mark.parametrize(
    ("channel_id", "valid"),
    [
        ("4f9c1c1e-8a2b-4a57-9d3e-0c5b1f2a7e61", True),
        ("run-1", True),
        ("", False),
        ("a" * 65, False),
        ("run 1", False),
        ("run\n1", False),
        ("../x", False),
    ],
)
def test_channel_id_format(channel_id: str, valid: bool) -> None:
    assert is_valid_channel_id(channel_id) is valid


@pytest.mark.parametrize("path", ["/ws/simulation/bad%20id", "/ws/batch/bad%20id"])
def test_malformed_channel_id_is_refused(client_factory, path: str) -> None:
    client = client_factory(None)

    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect(path, headers={"Origin": _ORIGIN}):
            pass

    assert closed.value.code == 1008


def test_channel_refuses_sockets_past_its_cap(client_factory, monkeypatch) -> None:
    monkeypatch.setattr(ws_manager, "MAX_CONNECTIONS_PER_CHANNEL", 1)
    client = client_factory(None)
    manager = ws_manager.get_connection_manager()
    headers = {"Origin": _ORIGIN}

    with client.websocket_connect("/ws/batch/batch-cap", headers=headers):
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect("/ws/batch/batch-cap", headers=headers):
                pass
        assert closed.value.code == 1013
        with client.websocket_connect("/ws/batch/batch-other", headers=headers):
            pass

    # Closing frees the slot.
    with client.websocket_connect("/ws/batch/batch-cap", headers=headers):
        pass
    assert "batch_batch-cap" not in manager._admitted


def test_server_refuses_sockets_past_its_cap(client_factory, monkeypatch) -> None:
    monkeypatch.setattr(ws_manager, "MAX_CONNECTIONS", 1)
    client = client_factory(None)
    headers = {"Origin": _ORIGIN}

    with client.websocket_connect("/ws/batch/batch-a", headers=headers):
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect("/ws/simulation/run-b", headers=headers):
                pass

    assert closed.value.code == 1013


def test_failed_subscribe_frees_the_slot() -> None:
    class _Socket:
        async def accept(self) -> None:
            return None

    class _Telemetry:
        def subscribe(self, run_id: str) -> None:
            raise RuntimeError("snapshot failed")

    manager = ws_manager.ConnectionManager()

    with pytest.raises(RuntimeError):
        asyncio.run(
            simulation_websocket(
                _Socket(), "run-1", manager, _Telemetry()  # type: ignore[arg-type]
            )
        )

    assert not manager._admitted and not manager._connections


def test_failed_accept_frees_the_slot() -> None:
    class _Socket:
        async def accept(self) -> None:
            raise RuntimeError("client went away")

    manager = ws_manager.ConnectionManager()

    with pytest.raises(RuntimeError):
        asyncio.run(manager.connect(_Socket(), "run-1"))  # type: ignore[arg-type]

    assert not manager._admitted


def test_oversized_client_frame_closes_the_socket(client_factory) -> None:
    client = client_factory(None)

    with client.websocket_connect(
        "/ws/batch/batch-1", headers={"Origin": _ORIGIN}
    ) as socket:
        socket.receive_json()
        socket.send_text("x" * MAX_CLIENT_FRAME_BYTES)
        socket.send_text("x" * (MAX_CLIENT_FRAME_BYTES + 1))
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_text()

    assert closed.value.code == 1009


def test_api_command_limits_websocket_frames() -> None:
    cmd = studio._api_command("127.0.0.1", 8000, reload=False)

    assert cmd[cmd.index("--ws-max-size") + 1] == str(MAX_CLIENT_FRAME_BYTES)


def test_rejected_host_closes_a_websocket_without_http_denial() -> None:
    sent: list[Message] = []

    async def app(scope: Scope, receive: Any, send: Any) -> None:
        raise AssertionError("the app must not be reached")

    async def send(message: Message) -> None:
        sent.append(message)

    scope: Scope = {"type": "websocket", "headers": [(b"host", b"evil.example")]}
    middleware = TrustedHostMiddleware(app, allowed_hosts=["localhost"])
    asyncio.run(middleware(scope, None, send))  # type: ignore[arg-type]

    assert sent == [{"type": "websocket.close", "code": 1008}]
