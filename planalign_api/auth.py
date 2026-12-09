"""Optional shared-token and session-cookie authentication for the PlanAlign API."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import secrets
import time

from fastapi import HTTPException, Request, WebSocket, status
from starlette.requests import HTTPConnection

from .config import APISettings, get_settings
from .origins import request_origin
from .sessions import SESSION_COOKIE_NAME, get_session_store, token_digest
from .token_throttle import TokenResult, client_key, get_token_throttle

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Sec-Fetch-Site values that show the request did not come from another site.
_ALLOWED_FETCH_SITES = frozenset({"same-origin", "none"})
TOO_MANY_ATTEMPTS_DETAIL = "Too many wrong tokens. Try again shortly."
# One header-token check per request, shared by middleware and dependencies so
# a wrong token is counted once.
_HEADER_TOKEN_SCOPE_KEY = "planalign.header_token_result"
# Set once a request has counted a wrong token, so it never counts twice.
_FAILURE_COUNTED_SCOPE_KEY = "planalign.token_failure_counted"
DISALLOWED_ORIGIN_DETAIL = (
    "This address is not an allowed origin. Add the Studio address to "
    "PLANALIGN_API_CORS_ORIGINS."
)


def _tokens_match(supplied_token: str | None, expected_token: str) -> bool:
    """Compare tokens in constant time; empty tokens never authenticate."""
    if not expected_token or not supplied_token:
        return False
    return secrets.compare_digest(
        supplied_token.encode("utf-8"),
        expected_token.encode("utf-8"),
    )


def _extract_bearer_token(authorization: str | None) -> str | None:
    """Extract the token from an Authorization: Bearer header, if present."""
    if authorization and authorization.startswith("Bearer "):
        return authorization.removeprefix("Bearer ")
    return None


def _is_origin_allowed(origin: str | None, allowed_origins: Sequence[str]) -> bool:
    """Return whether origin is present and allowed by the CORS configuration.

    ``Origin: null`` (sandboxed frames, file: pages, some redirects) is never
    allowed. Wildcard origins are rejected at settings validation.
    """
    return bool(origin and origin != "null" and origin in allowed_origins)


# A WebSocket handshake's own origin uses the matching http(s) scheme.
_ORIGIN_SCHEMES = {"ws": "http", "wss": "https"}
logger = logging.getLogger(__name__)
UNIDENTIFIED_LOG_INTERVAL_SECONDS = 10.0
_last_unidentified_log = float("-inf")
# One warning per process about an untrusted X-Forwarded-Proto: https.
_warned_untrusted_forwarded_proto = False


def _rightmost_forwarded_proto(conn: HTTPConnection) -> str:
    """Return the last X-Forwarded-Proto value, lower-cased.

    The rightmost value is the one added by the proxy nearest the API; values
    to its left came from further away and may have been supplied by a client.
    """
    values = ",".join(conn.headers.getlist("x-forwarded-proto")).split(",")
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


def _forwarded_https(conn: HTTPConnection, settings: APISettings) -> bool:
    """Return whether a trusted direct peer reports the browser used HTTPS."""
    if _rightmost_forwarded_proto(conn) != "https":
        return False
    peer = conn.client.host if conn.client else None
    if settings.is_trusted_proxy(peer):
        return True
    _warn_untrusted_forwarded_https_once(peer)
    return False


def request_is_https(conn: HTTPConnection, settings: APISettings) -> bool:
    """Whether the browser used HTTPS, per PLANALIGN_API_COOKIE_SECURE.

    Unset detects it per request: the API's own TLS, or X-Forwarded-Proto from
    a trusted proxy (PLANALIGN_API_TRUSTED_PROXIES). True always, false never.
    """
    if settings.cookie_secure is not None:
        return settings.cookie_secure
    return conn.url.scheme in ("https", "wss") or _forwarded_https(conn, settings)


def _is_trusted_origin(conn: HTTPConnection, origins: Sequence[str]) -> bool:
    """Return whether exactly one Origin was sent and it is trusted.

    Trusted means listed in PLANALIGN_API_CORS_ORIGINS, or the API's own origin
    (its own pages: /api/docs, and Studio when PLANALIGN_API_STUDIO_DIR is
    set). The Host header behind the own-origin comparison was already checked
    against PLANALIGN_API_ALLOWED_HOSTS. When the browser used HTTPS (see
    request_is_https) but the API sees plain HTTP, as behind a TLS proxy, the
    plain-http own origin is not trusted; list the https origin instead.
    """
    if len(origins) != 1:
        return False
    origin = origins[0]
    settings = get_settings()
    if _is_origin_allowed(origin, settings.cors_origins):
        return True
    scheme = _ORIGIN_SCHEMES.get(conn.url.scheme, conn.url.scheme)
    if scheme == "http" and request_is_https(conn, settings):
        return False
    own_origin = request_origin(scheme, conn.headers.get("host"))
    return own_origin is not None and origin == own_origin


def require_allowed_origin(request: Request) -> None:
    """Require one HTTP Origin header that is allowed or the API's own."""
    if not _is_trusted_origin(request, request.headers.getlist("origin")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=DISALLOWED_ORIGIN_DETAIL,
        )


def check_supplied_token(
    conn: HTTPConnection, supplied_token: str | None, expected_token: str
) -> TokenResult:
    """Compare a supplied token, throttled per client (see token_throttle).

    Requests that supply no token are not counted.
    """
    if not supplied_token or not expected_token:
        return TokenResult(valid=False)
    already_counted = bool(conn.scope.get(_FAILURE_COUNTED_SCOPE_KEY))
    client = client_key(conn, get_settings())
    result = get_token_throttle().check(
        client,
        lambda: _tokens_match(supplied_token, expected_token),
        count_failure=not already_counted,
    )
    # Refusals during a lockout are not logged; the wrong token that began
    # the lockout is.
    if not result.valid and result.retry_after is None and not already_counted:
        _log_auth_failure(conn, client, locked_out=result.lockout_started)
    if not result.valid and result.retry_after is None:
        conn.scope[_FAILURE_COUNTED_SCOPE_KEY] = True
    return result


def _log_auth_failure(
    conn: HTTPConnection, client: str | None, *, locked_out: bool
) -> None:
    """Warn about a refused token; the supplied token is never logged.

    A client that cannot be identified is never locked out, so its warnings
    are limited to one per UNIDENTIFIED_LOG_INTERVAL_SECONDS.
    """
    global _last_unidentified_log
    if client is None:
        now = time.monotonic()
        if now - _last_unidentified_log < UNIDENTIFIED_LOG_INTERVAL_SECONDS:
            return
        _last_unidentified_log = now
    logger.warning(
        "auth_failure reason=%s client=%s method=%s path=%r",
        "wrong_token_locked_out" if locked_out else "wrong_token",
        client or "unidentified",
        conn.scope.get("method", "WEBSOCKET"),
        conn.url.path,
    )


def too_many_attempts_error(retry_after: int) -> HTTPException:
    """429 for a client locked out after repeated wrong tokens."""
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=TOO_MANY_ATTEMPTS_DETAIL,
        headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
    )


def _header_token_result(request: Request, expected_token: str) -> TokenResult:
    cached = request.scope.get(_HEADER_TOKEN_SCOPE_KEY)
    if isinstance(cached, TokenResult):
        return cached
    bearer_token = _extract_bearer_token(request.headers.get("Authorization"))
    supplied_token = bearer_token or request.headers.get("X-API-Token")
    result = check_supplied_token(request, supplied_token, expected_token)
    request.scope[_HEADER_TOKEN_SCOPE_KEY] = result
    return result


def _has_valid_header_token(request: Request, expected_token: str) -> bool:
    return _header_token_result(request, expected_token).valid


def _has_valid_session_cookie(cookies: Mapping[str, str], expected_token: str) -> bool:
    if not expected_token:
        return False
    session_id = cookies.get(SESSION_COOKIE_NAME)
    return get_session_store().is_valid(
        session_id,
        token_digest=token_digest(expected_token),
    )


def _is_cross_site(request: Request) -> bool:
    """Return whether the browser says the request came from another site.

    An Origin header is decisive (more than one is never trusted). Without
    one, every Sec-Fetch-Site value must be same-origin or none, so a browser
    request that omits Origin is still caught; clients that send neither (CLI,
    scripts, curl) are not browser cross-site requests.
    """
    origins = request.headers.getlist("origin")
    if origins:
        return not _is_trusted_origin(request, origins)
    sites = {
        item.strip().lower()
        for value in request.headers.getlist("sec-fetch-site")
        for item in value.split(",")
        if item.strip()
    }
    return not sites <= _ALLOWED_FETCH_SITES


def is_cross_origin_write(request: Request) -> bool:
    """Return whether an unsafe-method request comes from a disallowed origin.

    Applies whether or not PLANALIGN_API_TOKEN is set, so a web page on another
    origin cannot change state through the user's browser. A valid header
    token proves the caller is not such a page, so it is exempt.
    """
    if request.method.upper() in SAFE_METHODS:
        return False
    expected_token = get_settings().api_token
    # A valid session cookie means a browser: its Origin decides, and any
    # header token it also sent is neither checked nor counted.
    if (
        expected_token is not None
        and not _has_valid_session_cookie(request.cookies, expected_token)
        and _has_valid_header_token(request, expected_token)
    ):
        return False
    return _is_cross_site(request)


def is_request_authenticated(request: Request) -> bool:
    """Return whether a request carries a valid header token or session cookie."""
    expected_token = get_settings().api_token
    if expected_token is None:
        return False
    return _has_valid_session_cookie(
        request.cookies, expected_token
    ) or _has_valid_header_token(request, expected_token)


def request_session_id(request: Request) -> str | None:
    """Return the valid session a request is signed in with, or None."""
    expected_token = get_settings().api_token
    if expected_token is None or not _has_valid_session_cookie(
        request.cookies, expected_token
    ):
        return None
    return request.cookies.get(SESSION_COOKIE_NAME)


async def require_api_token(request: Request) -> None:
    """Require the configured shared API token via header or session cookie."""
    expected_token = get_settings().api_token
    if expected_token is None:
        return

    # The session cookie is checked first, so a valid session never has a
    # stale header token checked or counted against it.
    if _has_valid_session_cookie(request.cookies, expected_token):
        if request.method.upper() not in SAFE_METHODS:
            require_allowed_origin(request)
        return

    header_result = _header_token_result(request, expected_token)
    if header_result.valid:
        return
    if header_result.retry_after is not None:
        raise too_many_attempts_error(header_result.retry_after)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="A valid PlanAlign API token is required.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _has_valid_websocket_bearer(websocket: WebSocket, expected_token: str) -> bool:
    bearer_token = _extract_bearer_token(websocket.headers.get("authorization"))
    return _tokens_match(bearer_token, expected_token)


def is_websocket_authenticated(websocket: WebSocket) -> bool:
    """Return whether the handshake credentials are valid right now.

    Checked again while the socket is open, so a socket stops being
    authenticated when its session signs out or expires, or the token changes.
    """
    expected_token = get_settings().api_token
    if expected_token is None:
        return True
    return _has_valid_websocket_bearer(
        websocket, expected_token
    ) or _has_valid_session_cookie(websocket.cookies, expected_token)


def websocket_session_id(websocket: WebSocket) -> str | None:
    """Return the session a WebSocket relies on, or None (token-less or Bearer)."""
    expected_token = get_settings().api_token
    if expected_token is None or _has_valid_websocket_bearer(websocket, expected_token):
        return None
    return websocket.cookies.get(SESSION_COOKIE_NAME)


async def require_websocket_api_token(websocket: WebSocket) -> bool:
    """Authorize a WebSocket via Bearer header or session cookie before accept.

    A wrong Bearer token counts toward the client's token throttle, and a
    locked-out client is refused with the same policy close.
    """
    expected_token = get_settings().api_token
    if expected_token is None:
        return True
    bearer_token = _extract_bearer_token(websocket.headers.get("authorization"))
    bearer_result = check_supplied_token(websocket, bearer_token, expected_token)
    if bearer_result.valid:
        return True
    if bearer_result.retry_after is None and _has_valid_session_cookie(
        websocket.cookies, expected_token
    ):
        return True

    await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
    return False


async def require_websocket_origin(websocket: WebSocket) -> bool:
    """Require one WebSocket handshake Origin that is allowed or the API's own."""
    if _is_trusted_origin(websocket, websocket.headers.getlist("origin")):
        return True

    await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
    return False
