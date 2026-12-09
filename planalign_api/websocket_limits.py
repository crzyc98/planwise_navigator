"""Limits on what a WebSocket client may send; imports nothing heavy.

Shared by the API and by the launchers that start uvicorn.
"""

from __future__ import annotations

import re

# Studio never sends frames. uvicorn refuses a larger one before buffering it
# (--ws-max-size), and the batch handler closes the socket under other servers.
MAX_CLIENT_FRAME_BYTES = 4096

# Run and batch ids are UUIDs; this also admits the short ids used in tests.
_CHANNEL_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def is_valid_channel_id(channel_id: str) -> bool:
    """Whether a run or batch id from a WebSocket path is well formed."""
    return _CHANNEL_ID.fullmatch(channel_id) is not None
