"""Close authenticated WebSockets once the credentials they opened with end.

A socket opened with a session cookie closes as soon as that session signs
out, and any token-authenticated socket closes within RECHECK_INTERVAL_SECONDS
of its session expiring or the configured token no longer matching. Without
PLANALIGN_API_TOKEN there is no session, and handlers run unwatched.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass
import logging
import threading
from typing import Any

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect, WebSocketState

from .auth import is_websocket_authenticated, websocket_session_id
from .config import get_settings

logger = logging.getLogger(__name__)

# Application close code (4000-4999 range) mirroring HTTP 401: the client should
# stop reconnecting and show sign-in. Studio's WebSocket hooks check for it.
SESSION_ENDED_CLOSE_CODE = 4401
SESSION_ENDED_REASON = "Session ended"
RECHECK_INTERVAL_SECONDS = 5.0


@dataclass(frozen=True, eq=False)
class _SocketWatch:
    """Wakes one socket's guard; set from any thread via its event loop."""

    loop: asyncio.AbstractEventLoop
    ended: asyncio.Event


_lock = threading.Lock()
_session_watches: dict[str, set[_SocketWatch]] = {}


def end_session_websockets(session_id: str | None) -> None:
    """Close every open WebSocket that authenticated with this session."""
    if not session_id:
        return
    with _lock:
        watches = list(_session_watches.get(session_id, ()))
    for watch in watches:
        try:
            watch.loop.call_soon_threadsafe(watch.ended.set)
        except RuntimeError:
            # The socket's event loop has closed; nothing left to wake.
            logger.debug("Skipped a WebSocket whose event loop is closed")


def _register(session_id: str | None, watch: _SocketWatch) -> None:
    if not session_id:
        return
    with _lock:
        _session_watches.setdefault(session_id, set()).add(watch)


def _unregister(session_id: str | None, watch: _SocketWatch) -> None:
    if not session_id:
        return
    with _lock:
        watches = _session_watches.get(session_id)
        if watches is None:
            return
        watches.discard(watch)
        if not watches:
            del _session_watches[session_id]


async def _wait_until_unauthenticated(
    websocket: WebSocket, ended: asyncio.Event
) -> None:
    """Return when the session signs out or the credentials stop being valid."""
    while True:
        try:
            await asyncio.wait_for(ended.wait(), timeout=RECHECK_INTERVAL_SECONDS)
            return
        except TimeoutError:
            if not is_websocket_authenticated(websocket):
                return


async def _close_session_ended(websocket: WebSocket) -> None:
    """Close with 4401, also before accept (the handshake is then refused)."""
    if websocket.application_state == WebSocketState.DISCONNECTED:
        return
    try:
        await websocket.close(
            code=SESSION_ENDED_CLOSE_CODE, reason=SESSION_ENDED_REASON
        )
    except (WebSocketDisconnect, RuntimeError, ConnectionError) as exc:
        logger.debug("WebSocket already closed when its session ended: %r", exc)


async def run_while_authenticated(
    websocket: WebSocket, handler: Coroutine[Any, Any, None]
) -> None:
    """Run a WebSocket handler, closing the socket with 4401 when auth ends."""
    if get_settings().api_token is None:
        await handler
        return

    session_id = websocket_session_id(websocket)
    watch = _SocketWatch(loop=asyncio.get_running_loop(), ended=asyncio.Event())
    _register(session_id, watch)
    try:
        # A sign-out between the handshake check and registration would not
        # have woken this watch, so check once more before the handler runs.
        if not is_websocket_authenticated(websocket):
            handler.close()
            await _close_session_ended(websocket)
            return
        await _run_guarded(websocket, handler, watch.ended)
    finally:
        _unregister(session_id, watch)


async def _run_guarded(
    websocket: WebSocket, handler: Coroutine[Any, Any, None], ended: asyncio.Event
) -> None:
    """Run handler until it ends or its credentials do, whichever is first."""
    handler_task = asyncio.ensure_future(handler)
    guard_task = asyncio.ensure_future(_wait_until_unauthenticated(websocket, ended))
    try:
        await asyncio.wait(
            {handler_task, guard_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if handler_task.done():
            handler_task.result()
            return
        handler_task.cancel()
        await asyncio.wait({handler_task})
        await _close_session_ended(websocket)
        logger.info("Closed a WebSocket whose session ended")
    finally:
        guard_task.cancel()
        handler_task.cancel()
        # Let the handler's own cleanup (unsubscribe, disconnect) finish.
        await asyncio.wait({guard_task, handler_task})
