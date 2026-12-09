"""Single-use, short-lived tickets for browser artifact downloads.

A ticket is a random id held in memory until it is redeemed or expires; it
carries no data and is not derived from PLANALIGN_API_TOKEN. A ticket issued
to a signed-in browser stops working when that session signs out or expires.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
import secrets
import threading
import time

from fastapi import HTTPException, status

from ..config import get_settings
from ..sessions import get_session_store, token_digest

TICKET_TTL_SECONDS = 60
MAX_OUTSTANDING_TICKETS = 1024


@dataclass(frozen=True)
class ArtifactTicket:
    """What one ticket lets its holder download, and until when."""

    scenario_id: str
    artifact_path: str
    expires_at: float
    session_id: str | None


class ArtifactTicketStore:
    """Thread-safe, bounded in-memory store of unredeemed tickets."""

    def __init__(
        self,
        *,
        max_tickets: int = MAX_OUTSTANDING_TICKETS,
        ttl_seconds: float = TICKET_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_tickets = max_tickets
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._tickets: OrderedDict[str, ArtifactTicket] = OrderedDict()

    def issue(
        self, scenario_id: str, artifact_path: str, session_id: str | None = None
    ) -> str:
        """Store a new ticket, dropping expired ones and then the oldest if full."""
        ticket_id = secrets.token_urlsafe(32)
        with self._lock:
            now = self._clock()
            for expired in [k for k, t in self._tickets.items() if t.expires_at <= now]:
                del self._tickets[expired]
            while len(self._tickets) >= self._max_tickets:
                self._tickets.popitem(last=False)
            self._tickets[ticket_id] = ArtifactTicket(
                scenario_id, artifact_path, now + self._ttl_seconds, session_id
            )
        return ticket_id

    def redeem(self, ticket_id: str) -> ArtifactTicket | None:
        """Remove and return an unexpired ticket; a ticket redeems once."""
        with self._lock:
            ticket = self._tickets.pop(ticket_id, None)
            if ticket is None or ticket.expires_at <= self._clock():
                return None
            return ticket

    def clear(self) -> None:
        """Forget every ticket."""
        with self._lock:
            self._tickets.clear()


_ticket_store = ArtifactTicketStore()


def get_artifact_ticket_store() -> ArtifactTicketStore:
    """Return the process-wide ticket store."""
    return _ticket_store


def create_artifact_ticket(
    scenario_id: str, artifact_path: str, session_id: str | None = None
) -> str:
    """Issue a ticket, bound to ``session_id`` when the caller has a session."""
    return _ticket_store.issue(scenario_id, artifact_path, session_id)


def _session_is_live(session_id: str) -> bool:
    expected_token = get_settings().api_token
    return expected_token is not None and get_session_store().is_valid(
        session_id, token_digest=token_digest(expected_token)
    )


def verify_artifact_ticket(ticket_id: str) -> tuple[str, str]:
    """Redeem a ticket once, returning its scenario id and artifact path."""
    ticket = _ticket_store.redeem(ticket_id)
    if ticket is None or (
        ticket.session_id is not None and not _session_is_live(ticket.session_id)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or expired artifact download link",
        )
    return ticket.scenario_id, ticket.artifact_path
