"""API configuration settings."""

import ipaddress
import json
import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Annotated, List

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from .origins import normalize_origin
from .token_policy import api_token_problem
from .trusted_hosts import LOOPBACK_HOSTS, normalize_host

logger = logging.getLogger(__name__)

_WILDCARD_BIND_HOSTS = {"0.0.0.0", "::", "[::]", ""}


def validate_api_token_value(value: str | None) -> str | None:
    """Reject short or easily guessed API tokens without echoing them."""
    problem = api_token_problem(value)
    if problem is not None:
        raise ValueError(problem)
    return value


_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
_IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
_IPV4_MAPPED_PREFIX = 96


def _unmapped_address(address: _IPAddress) -> _IPAddress:
    """Return the IPv4 address inside an IPv4-mapped IPv6 address."""
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def _proxy_network(entry: str) -> _IPNetwork:
    """Parse a trusted-proxy IP or CIDR, unwrapping IPv4-mapped IPv6 forms."""
    network = ipaddress.ip_network(entry.strip(), strict=False)
    mapped = _unmapped_address(network.network_address)
    if mapped == network.network_address or network.prefixlen < _IPV4_MAPPED_PREFIX:
        return network
    return ipaddress.IPv4Network(
        f"{mapped}/{network.prefixlen - _IPV4_MAPPED_PREFIX}", strict=False
    )


# Settings of the removed workspace sync. They are dropped with a warning so an
# old .env file does not stop the API or the CLI from starting.
RETIRED_SETTINGS = frozenset(
    {
        "PLANALIGN_API_GIT_REMOTE_ALLOWED_SCHEMES",
        "PLANALIGN_API_GIT_REMOTE_ALLOWED_HOSTS",
        "PLANALIGN_API_GIT_REMOTE_ALLOW_PRIVATE_NETWORKS",
    }
)


@lru_cache(maxsize=None)
def _warn_retired_settings(names: tuple[str, ...]) -> None:
    """Warn once per process for each set of retired settings found."""
    logger.warning(
        "Ignoring %s: workspace sync was removed and these settings no longer "
        "do anything. Remove them from .env or the environment; see 'Files left "
        "by workspace sync' in docs/runbook.md.",
        ", ".join(names),
    )


class APISettings(BaseSettings):
    """Configuration for the PlanAlign API server."""

    model_config = SettingsConfigDict(
        env_prefix="PLANALIGN_API_",
        env_file=".env",
        hide_input_in_errors=True,
    )

    # Server
    host: str = "127.0.0.1"
    port: int = 8000
    debug: bool = False
    # validation_alias preserves the public PLANALIGN_API_TOKEN environment
    # variable while the class-wide PLANALIGN_API_ prefix serves other fields.
    api_token: str | None = Field(
        default=None, validation_alias="PLANALIGN_API_TOKEN", repr=False
    )
    session_ttl_hours: float = Field(default=12.0, gt=0)
    # Session cookie Secure flag (PLANALIGN_API_COOKIE_SECURE): unset detects
    # HTTPS per request, true always sets it, false never does.
    cookie_secure: bool | None = None
    # Peers whose X-Forwarded-Proto is honoured when detecting HTTPS
    # (PLANALIGN_API_TRUSTED_PROXIES, comma-separated or a JSON list of IPs or
    # CIDRs). Loopback peers are always trusted.
    trusted_proxies: Annotated[List[str], NoDecode] = []
    # /api/docs, /api/redoc and /api/openapi.json (PLANALIGN_API_DOCS_ENABLED).
    # Off by default unless the API runs on loopback without a token.
    docs_enabled: bool = False
    # Built Studio served from the API's own origin (PLANALIGN_API_STUDIO_DIR,
    # set by `planalign studio --production`). Unset serves no Studio files.
    studio_dir: Path | None = None

    # Storage
    workspaces_root: Path = Field(
        default_factory=lambda: Path(__file__).parent.parent / "workspaces"
    )
    storage_limit_gb: float = 10.0
    # Development-only escape hatch for legacy local databases. Production API
    # requests must resolve to scenario or workspace storage.
    allow_project_db_fallback: bool = False

    # CORS (for the local Studio dev server). PLANALIGN_API_CORS_ORIGINS takes
    # a comma-separated list or a JSON list.
    cors_origins: Annotated[List[str], NoDecode] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]

    # Host header allowlist for HTTP and WebSocket requests. The bind host is
    # added automatically when it is a specific address (see trusted_hosts).
    # NoDecode lets the env var be a plain comma-separated list.
    allowed_hosts: Annotated[List[str], NoDecode] = ["localhost", "127.0.0.1", "::1"]

    # WebSocket
    telemetry_interval_ms: int = 500
    recent_events_limit: int = 20

    # Background tasks
    # Studio runs simulations one at a time unless a server raises this.
    max_concurrent_simulations: int = Field(default=1, ge=1)
    # Maximum jobs waiting for a simulation slot per job type (429 beyond this).
    max_queued_jobs_per_type: int = Field(default=10, ge=0)
    # In-memory operation-history retention. Active operations are always kept.
    batch_operation_ttl_seconds: float = Field(default=3600.0, gt=0)
    batch_operation_max_entries: int = Field(default=100, gt=0)
    bulk_import_operation_ttl_seconds: float = Field(default=3600.0, gt=0)
    bulk_import_operation_max_entries: int = Field(default=100, gt=0)
    # Finished census roll-forward jobs (PLANALIGN_API_CENSUS_ROLLFORWARD_JOB_*).
    census_rollforward_job_ttl_seconds: float = Field(
        default=3600.0, gt=0, le=30 * 24 * 3600, allow_inf_nan=False
    )
    census_rollforward_job_max_entries: int = Field(default=100, gt=0)
    # Finished parameter fit/backtest jobs kept per workspace (#588). Running
    # jobs are never pruned.
    param_fit_max_jobs_per_workspace: int = Field(default=20, gt=0)
    # Parameter fits running at once (PLANALIGN_API_MAX_CONCURRENT_FITS). Fits
    # run no simulation, so they skip the simulation slot and get 429 past this.
    max_concurrent_fits: int = Field(default=2, ge=1)
    # Bulk workspace exports running at once
    # (PLANALIGN_API_MAX_CONCURRENT_BULK_EXPORTS); 429 past this.
    max_concurrent_bulk_exports: int = Field(default=2, ge=1)
    # Total size of finished bulk export archives kept for download
    # (PLANALIGN_API_BULK_EXPORT_MAX_RETAINED_BYTES). Older exports are removed
    # first; the newest finished export is always kept.
    bulk_export_max_retained_bytes: int = Field(default=10 * 1024**3, gt=0)

    # Workspace import archive extraction limits (PLANALIGN_API_IMPORT_MAX_*)
    import_max_unpacked_bytes: int = Field(default=10 * 1024 * 1024 * 1024, gt=0)
    import_max_member_bytes: int = Field(default=4 * 1024 * 1024 * 1024, gt=0)
    import_max_member_count: int = Field(default=10_000, gt=0)
    # Census .xlsx uploads: total uncompressed size of the workbook archive
    # (PLANALIGN_API_IMPORT_XLSX_MAX_UNPACKED_BYTES)
    import_xlsx_max_unpacked_bytes: int = Field(default=512 * 1024 * 1024, gt=0)

    # Default config path
    default_config_path: Path = Field(
        default_factory=lambda: Path("config/simulation_config.yaml")
    )

    # Default scan root for the Studio ensemble-database picker
    ensembles_root: Path = Field(default_factory=lambda: Path("var/ensembles"))

    # Optimizer runs started through the API write only under this root
    optimizer_runs_root: Path = Field(
        default_factory=lambda: Path("var/optimizer_runs")
    )
    # Largest max_runs one optimizer request may ask for
    # (PLANALIGN_API_OPTIMIZER_MAX_RUNS). Each run is a full simulation; the
    # ceiling keeps the validate preview's seed-phase sampling bounded.
    optimizer_max_runs: int = Field(default=200, ge=1, le=10_000)

    @field_validator("api_token")
    @classmethod
    def validate_api_token(cls, value: str | None) -> str | None:
        """Enforce minimum length and non-blank content when a token is set."""
        return validate_api_token_value(value)

    @field_validator(
        "allowed_hosts",
        "cors_origins",
        "trusted_proxies",
        mode="before",
    )
    @classmethod
    def _split_comma_separated(cls, value: object) -> object:
        """Accept comma-separated env values in addition to JSON lists."""
        if not isinstance(value, str):
            return value
        if value.lstrip().startswith("["):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                parsed = None  # e.g. "[::1]" is a host, not a JSON list
            if isinstance(parsed, list):
                return parsed
        return [item.strip() for item in value.split(",") if item.strip()]

    @field_validator("cookie_secure", "studio_dir", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        """Treat a blank PLANALIGN_API_COOKIE_SECURE= or _STUDIO_DIR= as unset."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("allowed_hosts")
    @classmethod
    def validate_allowed_hosts(cls, value: List[str]) -> List[str]:
        """Require explicit, valid host names; wildcards are not supported."""
        if not value:
            raise ValueError("PLANALIGN_API_ALLOWED_HOSTS must list at least one host")
        if any("*" in host for host in value):
            raise ValueError(
                "PLANALIGN_API_ALLOWED_HOSTS does not support wildcards; "
                "list each host name explicitly"
            )
        if any(not normalize_host(host) for host in value):
            raise ValueError(
                "PLANALIGN_API_ALLOWED_HOSTS contains an invalid host entry"
            )
        return value

    @field_validator("cors_origins")
    @classmethod
    def validate_cors_origins(cls, value: List[str]) -> List[str]:
        """Normalise origins to browser form; reject wildcards, null and paths.

        Wildcards are refused because the API always allows credentials.
        """
        try:
            normalized = [normalize_origin(entry) for entry in value]
        except ValueError as exc:
            raise ValueError(
                f"PLANALIGN_API_CORS_ORIGINS: {exc}. List each Studio origin as "
                "scheme://host[:port], for example http://localhost:5173"
            ) from exc
        return list(dict.fromkeys(normalized))

    @field_validator("trusted_proxies")
    @classmethod
    def validate_trusted_proxies(cls, value: List[str]) -> List[str]:
        """Require each trusted proxy to be an IP address or CIDR network."""
        for entry in value:
            try:
                _proxy_network(entry)
            except ValueError as exc:
                raise ValueError(
                    "PLANALIGN_API_TRUSTED_PROXIES contains an invalid IP or CIDR "
                    f"entry: {entry!r}"
                ) from exc
        return value

    def is_trusted_proxy(self, peer: str | None) -> bool:
        """Return whether a direct peer may set X-Forwarded-Proto."""
        try:
            address = _unmapped_address(ipaddress.ip_address(peer or ""))
        except ValueError:
            return False
        return address.is_loopback or any(
            address in _proxy_network(entry) for entry in self.trusted_proxies
        )

    @property
    def serves_docs(self) -> bool:
        """Whether the API docs pages and OpenAPI schema are registered.

        Without PLANALIGN_API_DOCS_ENABLED they are also served only to
        loopback clients (checked per request in main.py).
        """
        local_open = self.api_token is None and self.host in LOOPBACK_HOSTS
        return self.docs_enabled or local_open

    @property
    def trusted_hosts(self) -> List[str]:
        """Allowed Host values, plus the bind host when it is a specific address."""
        if self.host in _WILDCARD_BIND_HOSTS or self.host in self.allowed_hosts:
            return list(self.allowed_hosts)
        return [*self.allowed_hosts, self.host]

    @property
    def ensemble_roots(self) -> List[Path]:
        """Where API callers may read ensemble databases: the picker root, and
        workspaces, where Studio ensemble jobs write their databases."""
        return [self.ensembles_root, self.workspaces_root]

    @model_validator(mode="before")
    @classmethod
    def _drop_retired_settings(cls, data: object) -> object:
        """Drop the retired sync settings instead of refusing them as unknown."""
        found = {key.upper() for key in os.environ if key.upper() in RETIRED_SETTINGS}
        if isinstance(data, dict):
            retired = [key for key in data if str(key).upper() in RETIRED_SETTINGS]
            found.update(str(key).upper() for key in retired)
            data = {key: value for key, value in data.items() if key not in retired}
        if found:
            _warn_retired_settings(tuple(sorted(found)))
        return data

    @model_validator(mode="after")
    def validate_network_security(self) -> "APISettings":
        """Flag unauthenticated remote bindings."""
        if self.host not in LOOPBACK_HOSTS and not self.api_token:
            logger.warning(
                "SECURITY WARNING: PlanAlign API is bound to non-loopback host %s "
                "without PLANALIGN_API_TOKEN; all API routes are unauthenticated.",
                self.host,
            )

        return self


# Global settings instance
settings = APISettings()


def get_settings() -> APISettings:
    """Get the global settings instance."""
    return settings
