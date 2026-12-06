"""Session sign-in and sign-out endpoints for Studio."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from ..auth import (
    check_supplied_token,
    is_request_authenticated,
    request_is_https,
    require_allowed_origin,
    too_many_attempts_error,
)
from ..config import APISettings, get_settings
from ..models.auth import SessionSignInRequest, SessionStatusResponse
from ..session_sockets import end_session_websockets
from ..sessions import SESSION_COOKIE_NAME, get_session_store, token_digest

router = APIRouter()
_INVALID_TOKEN_DETAIL = "Invalid PlanAlign API token."


def _verify_sign_in_token(
    request: Request, supplied_token: str, expected_token: str
) -> None:
    """Check the token through the shared per-client token throttle."""
    result = check_supplied_token(request, supplied_token, expected_token)
    if result.retry_after is not None:
        raise too_many_attempts_error(result.retry_after)
    if not result.valid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_INVALID_TOKEN_DETAIL,
        )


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

    _verify_sign_in_token(request, body.token, expected_token)

    store = get_session_store()
    ttl_seconds = settings.session_ttl_hours * 3600
    session_id = store.create(
        ttl_seconds,
        token_digest=token_digest(expected_token),
    )
    # The new session exists before the old one's sockets are told to end,
    # so a socket that reconnects at once finds the browser signed in.
    existing_session_id = request.cookies.get(SESSION_COOKIE_NAME)
    if existing_session_id and existing_session_id != session_id:
        store.revoke(existing_session_id)
        end_session_websockets(existing_session_id)

    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_id,
        max_age=int(ttl_seconds),
        path="/",
        httponly=True,
        samesite="strict",
        secure=request_is_https(request, settings),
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
        secure=request_is_https(request, settings),
    )
    return response
