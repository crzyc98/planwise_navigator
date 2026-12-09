"""Per-client throttling of API token checks.

Every place a supplied token is compared with PLANALIGN_API_TOKEN (Studio
sign-in, Bearer and X-API-Token headers, WebSocket handshakes) goes through
TokenThrottle.check. A client may supply MAX_FAILED_TOKENS wrong tokens within
FAILURE_WINDOW_SECONDS; it is then refused, before any comparison, for
LOCKOUT_SECONDS. A correct token clears the count. Requests that supply no
token, or use a session cookie, are never counted.

When the client cannot be told apart from others (no peer address, the
API's own bind address, or a loopback or trusted-proxy peer that did not
forward the client's address), nothing is throttled, so one client can never
lock out everyone behind the same address. Studio's Vite dev server forwards
no client address, so requests through it are never throttled.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
import ipaddress
import math
import threading
import time

from starlette.requests import HTTPConnection

from .config import APISettings

MAX_FAILED_TOKENS = 10
FAILURE_WINDOW_SECONDS = 300.0
LOCKOUT_SECONDS = 60.0
MAX_TRACKED_CLIENTS = 4096
# IPv6 clients usually control a whole /64, so it counts as one client.
_IPV6_CLIENT_PREFIX = 64

_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True)
class TokenResult:
    """Outcome of one token check; retry_after is set when locked out.

    lockout_started marks the wrong token that began a lockout.
    """

    valid: bool
    retry_after: int | None = None
    lockout_started: bool = False


@dataclass
class _ClientRecord:
    failures: int
    window_start: float
    locked_until: float = 0.0


class TokenThrottle:
    """Thread-safe, bounded record of wrong tokens per client."""

    def __init__(
        self,
        *,
        max_failures: int = MAX_FAILED_TOKENS,
        window_seconds: float = FAILURE_WINDOW_SECONDS,
        lockout_seconds: float = LOCKOUT_SECONDS,
        max_clients: int = MAX_TRACKED_CLIENTS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_failures = max_failures
        self._window_seconds = window_seconds
        self._lockout_seconds = lockout_seconds
        self._max_clients = max_clients
        self._clock = clock
        self._lock = threading.Lock()
        self._clients: OrderedDict[str, _ClientRecord] = OrderedDict()

    def check(
        self,
        client: str | None,
        verify: Callable[[], bool],
        *,
        count_failure: bool = True,
    ) -> TokenResult:
        """Refuse a locked-out client, else verify and count in one step.

        The comparison runs under the lock, so parallel wrong attempts cannot
        all slip past the limit. ``client`` None means it cannot be told
        apart from others; it is never throttled. ``count_failure`` False
        checks without counting (a request that already counted one).
        """
        if client is None:
            return TokenResult(valid=verify())
        with self._lock:
            now = self._clock()
            record = self._clients.get(client)
            if record is not None and record.locked_until > now:
                return TokenResult(
                    valid=False, retry_after=math.ceil(record.locked_until - now)
                )
            if verify():
                self._clients.pop(client, None)
                return TokenResult(valid=True)
            locked = count_failure and self._record_failure_locked(client, record, now)
            return TokenResult(valid=False, lockout_started=locked)

    def _record_failure_locked(
        self, client: str, record: _ClientRecord | None, now: float
    ) -> bool:
        """Count one wrong token; return whether it began a lockout."""
        if record is None or now - record.window_start >= self._window_seconds:
            record = _ClientRecord(failures=0, window_start=now)
        record.failures += 1
        locked = record.failures >= self._max_failures
        if locked:
            record.locked_until = now + self._lockout_seconds
            record.failures = 0
            record.window_start = now
        self._clients[client] = record
        self._clients.move_to_end(client)
        self._evict_locked(now)
        return locked

    def _evict_locked(self, now: float) -> None:
        """Drop the least recently seen clients, unlocked ones first."""
        while len(self._clients) > self._max_clients:
            victim = next(
                (key for key, rec in self._clients.items() if rec.locked_until <= now),
                next(iter(self._clients)),
            )
            del self._clients[victim]

    def clear(self) -> None:
        """Forget every client."""
        with self._lock:
            self._clients.clear()


def _parse_ip(value: str) -> _IPAddress | None:
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def parse_forwarded_ip(entry: str) -> _IPAddress | None:
    """Parse one X-Forwarded-For entry: ip, ip:port, [ipv6] or [ipv6]:port."""
    value = entry.strip().strip('"')
    if value.startswith("["):
        end = value.find("]")
        return _parse_ip(value[1:end]) if end > 0 else None
    if value.count(":") == 1:
        value = value.split(":", 1)[0]
    return _parse_ip(value)


def forwarded_entries(conn: HTTPConnection) -> list[str]:
    """Every X-Forwarded-For entry, leftmost first."""
    return [
        item
        for value in conn.headers.getlist("x-forwarded-for")
        for item in value.split(",")
    ]


def _is_own_lan_address(address: _IPAddress, settings: APISettings) -> bool:
    """Whether the peer is the API's own non-loopback bind address.

    That is where Studio's Vite dev server comes from when the API is bound
    to a LAN address. Loopback peers are handled as proxies instead.
    """
    return not address.is_loopback and address == _parse_ip(settings.host.strip("[]"))


def client_key(conn: HTTPConnection, settings: APISettings) -> str | None:
    """Return the throttling key for this client, or None if it is ambiguous.

    X-Forwarded-For is read right to left only past loopback and
    PLANALIGN_API_TRUSTED_PROXIES hops. If the walk ends on such a hop (no
    usable forwarded address), there is no peer address, or the peer is the
    API's own bind address, the client cannot be told apart from others and
    None is returned.
    """
    address = _parse_ip(conn.client.host) if conn.client else None
    if address is None or _is_own_lan_address(address, settings):
        return None
    forwarded = forwarded_entries(conn)
    while settings.is_trusted_proxy(str(address)):
        hop = parse_forwarded_ip(forwarded.pop()) if forwarded else None
        if hop is None:
            return None
        address = hop
    if isinstance(address, ipaddress.IPv6Address):
        return str(
            ipaddress.IPv6Network(f"{address}/{_IPV6_CLIENT_PREFIX}", strict=False)
        )
    return str(address)


_token_throttle = TokenThrottle()


def get_token_throttle() -> TokenThrottle:
    """Return the process-wide token throttle."""
    return _token_throttle
