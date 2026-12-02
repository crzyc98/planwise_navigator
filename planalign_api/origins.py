"""Parse and compare web origins the way browsers serialise them."""

from __future__ import annotations

from urllib.parse import urlsplit

_DEFAULT_PORTS = {"http": 80, "https": 443}


def normalize_origin(value: str) -> str:
    """Return ``scheme://host[:port]`` in browser form, or raise ValueError.

    Accepts one trailing slash, any letter case and an explicit default port,
    so ``HTTPS://Studio.Example.com:443/`` becomes ``https://studio.example.com``.
    """
    text = value.strip()
    if "*" in text or text.lower() == "null":
        raise ValueError(f"{text!r} is not allowed; list each origin explicitly")
    parts = urlsplit(text.removesuffix("/"))
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.hostname:
        raise ValueError(f"{text!r} is not an http(s)://host[:port] origin")
    if parts.path or parts.query or parts.fragment or "@" in parts.netloc:
        raise ValueError(f"{text!r} must be only scheme://host[:port]")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"{text!r} has an invalid port") from exc
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    if port is None or port == _DEFAULT_PORTS[scheme]:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def request_origin(scheme: str, host_header: str | None) -> str | None:
    """Return the origin a request was addressed to, or None if malformed."""
    if not host_header:
        return None
    try:
        return normalize_origin(f"{scheme}://{host_header}")
    except ValueError:
        return None
