"""Per-address throttling for Studio sign-in (POST /api/auth/session).

Each client address may fail MAX_FAILED_SIGN_INS times within
FAILURE_WINDOW_SECONDS; it is then refused, correct token or not, for
LOCKOUT_SECONDS. Other addresses are unaffected, and a successful sign-in
clears the address's count. At most MAX_TRACKED_CLIENTS addresses are kept;
the least recently seen is dropped first.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
import ipaddress
import math
import threading
import time

from fastapi import Request

from .config import APISettings

MAX_FAILED_SIGN_INS = 10
FAILURE_WINDOW_SECONDS = 300.0
LOCKOUT_SECONDS = 60.0
MAX_TRACKED_CLIENTS = 4096
# IPv6 clients usually control a whole /64, so it counts as one address.
_IPV6_CLIENT_PREFIX = 64
_MAX_CLIENT_KEY_LENGTH = 64


@dataclass
class _ClientRecord:
    failures: int
    window_start: float
    locked_until: float = 0.0


class SignInThrottle:
    """Thread-safe, bounded record of failed sign-ins per client address."""

    def __init__(
        self,
        *,
        max_failures: int = MAX_FAILED_SIGN_INS,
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

    def retry_after(self, client: str) -> int | None:
        """Seconds until client may try again, or None when it is not locked out."""
        with self._lock:
            record = self._clients.get(client)
            remaining = record.locked_until - self._clock() if record else 0.0
        return math.ceil(remaining) if remaining > 0 else None

    def record_failure(self, client: str) -> None:
        """Count a failed sign-in, locking the client out at the limit."""
        with self._lock:
            now = self._clock()
            record = self._clients.get(client)
            if record is None or now - record.window_start >= self._window_seconds:
                record = _ClientRecord(failures=0, window_start=now)
            record.failures += 1
            if record.failures >= self._max_failures:
                record.locked_until = now + self._lockout_seconds
                record.failures = 0
                record.window_start = now
            self._clients[client] = record
            self._clients.move_to_end(client)
            while len(self._clients) > self._max_clients:
                self._clients.popitem(last=False)

    def record_success(self, client: str) -> None:
        """Forget a client's failures after it signs in."""
        with self._lock:
            self._clients.pop(client, None)

    def clear(self) -> None:
        """Forget every client."""
        with self._lock:
            self._clients.clear()


def _parse_ip(
    value: str | None,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        address = ipaddress.ip_address((value or "").strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def client_address(request: Request, settings: APISettings) -> str:
    """Return the throttling key for the client that sent this request.

    X-Forwarded-For is read right to left only while the hop it came from is
    loopback or in PLANALIGN_API_TRUSTED_PROXIES, the same rule as
    X-Forwarded-Proto, so a client cannot choose its own address.
    """
    peer = request.client.host if request.client else ""
    address = _parse_ip(peer)
    if address is None:
        return peer[:_MAX_CLIENT_KEY_LENGTH] or "unknown"
    forwarded = [
        item
        for value in request.headers.getlist("x-forwarded-for")
        for item in value.split(",")
    ]
    while forwarded and settings.is_trusted_proxy(str(address)):
        hop = _parse_ip(forwarded.pop())
        if hop is None:
            break
        address = hop
    if isinstance(address, ipaddress.IPv6Address):
        network = ipaddress.IPv6Network(
            f"{address}/{_IPV6_CLIENT_PREFIX}", strict=False
        )
        return str(network)
    return str(address)


_sign_in_throttle = SignInThrottle()


def get_sign_in_throttle() -> SignInThrottle:
    """Return the process-wide sign-in throttle."""
    return _sign_in_throttle
