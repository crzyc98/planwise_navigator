"""Session sign-in and sign-out endpoints for Studio."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from ..auth import (
    _tokens_match,
    is_request_authenticated,
    require_allowed_origin,
)
from ..config import APISettings, get_settings
from ..models.auth import SessionSignInRequest, SessionStatusResponse
from ..session_sockets import end_session_websockets
from ..sessions import SESSION_COOKIE_NAME, get_session_store, token_digest
from ..sign_in_throttle import client_address, get_sign_in_throttle

router = APIRouter()
logger = logging.getLogger(__name__)
# One warning per process about an untrusted X-Forwarded-Proto: https.
_warned_untrusted_forwarded_proto = False


def _rightmost_forwarded_proto(request: Request) -> str:
    """Return the last X-Forwarded-Proto value, lower-cased.

    The rightmost value is the one added by the proxy nearest the API; values
    to its left came from further away and may have been supplied by a client.
    """
    values = ",".join(request.headers.getlist("x-forwarded-proto")).split(",")
    return values[-1].strip().lower()


def _warn_untrusted_forwarded_https_once(peer: str | None) -> None:
    global _warned_untrusted_forwarded_proto
    if _warned_untrusted_forwarded_proto:
        return
    _warned_untrusted_forwarded_proto = True
    logger.warning(
        "Ignoring X-Forwarded-Proto: https from %s, which is not a trusted proxy; "
        "the session cookie is issued without Secure. List the proxy in "
        "PLANALIGN_API_TRUSTED_PROXIES or set PLANALIGN_API_COOKIE_SECURE=true.",
        peer,
    )


def _forwarded_https(request: Request, settings: APISettings) -> bool:
    """Return whether a trusted direct peer reports the browser used HTTPS."""
    if _rightmost_forwarded_proto(request) != "https":
        return False
    peer = request.client.host if request.client else None
    if settings.is_trusted_proxy(peer):
        return True
    _warn_untrusted_forwarded_https_once(peer)
    return False


def _cookie_secure(request: Request, settings: APISettings) -> bool:
    """Decide the session cookie's Secure flag (PLANALIGN_API_COOKIE_SECURE)."""
    if settings.cookie_secure is not None:
        return settings.cookie_secure
    return request.url.scheme == "https" or _forwarded_https(request, settings)


_INVALID_TOKEN_DETAIL = "Invalid PlanAlign API token."
_TOO_MANY_ATTEMPTS_DETAIL = "Too many sign-in attempts. Try again shortly."


def _verify_sign_in_token(
    supplied_token: str, expected_token: str, client: str
) -> None:
    """Check the token, refusing addresses locked out after repeated failures."""
    throttle = get_sign_in_throttle()
    retry_after = throttle.retry_after(client)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=_TOO_MANY_ATTEMPTS_DETAIL,
            headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
        )
    if not _tokens_match(supplied_token, expected_token):
        throttle.record_failure(client)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_INVALID_TOKEN_DETAIL,
        )
    throttle.record_success(client)


@router.get("/session", response_model=SessionStatusResponse)
def get_session_status(
    request: Request,
    response: Response,
    settings: APISettings = Depends(get_settings),
) -> SessionStatusResponse:
    """Return whether authentication is required and whether the caller has a session."""
    response.headers["Cache-Control"] = "no-store"
    auth_required = settings.api_token is not None
    authenticated = auth_required and is_request_authenticated(request)
    return SessionStatusResponse(
        auth_required=auth_required,
        authenticated=authenticated,
    )


@router.post(
    "/session",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_allowed_origin)],
)
def create_session(
    body: SessionSignInRequest,
    request: Request,
    settings: APISettings = Depends(get_settings),
) -> Response:
    """Verify the shared token and set an HttpOnly session cookie."""
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    response.headers["Cache-Control"] = "no-store"
    expected_token = settings.api_token
    if expected_token is None:
        return response

    _verify_sign_in_token(body.token, expected_token, client_address(request, settings))

    store = get_session_store()
    existing_session_id = request.cookies.get(SESSION_COOKIE_NAME)
    if existing_session_id:
        store.revoke(existing_session_id)
        end_session_websockets(existing_session_id)

    ttl_seconds = settings.session_ttl_hours * 3600
    session_id = store.create(
        ttl_seconds,
        token_digest=token_digest(expected_token),
    )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_id,
        max_age=int(ttl_seconds),
        path="/",
        httponly=True,
        samesite="strict",
        secure=_cookie_secure(request, settings),
    )
    return response


@router.delete(
    "/session",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_allowed_origin)],
)
def delete_session(
    request: Request,
    settings: APISettings = Depends(get_settings),
) -> Response:
    """Revoke the current session, close its WebSockets and clear the cookie."""
    session_id = request.cookies.get(SESSION_COOKIE_NAME)
    if session_id:
        get_session_store().revoke(session_id)
        end_session_websockets(session_id)

    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    response.headers["Cache-Control"] = "no-store"
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="strict",
        secure=_cookie_secure(request, settings),
    )
    return response
