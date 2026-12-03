"""Configure sqlparse token limits for large dbt SQL models.

This module provides a centralized configuration for sqlparse's MAX_GROUPING_TOKENS
limit. sqlparse 0.5.4+ introduced DoS protection that limits token processing to
10,000 tokens, but our complex dbt models (especially fct_workforce_snapshot.sql)
can exceed this limit in Year 2+ simulations.

The configuration is applied at import time to ensure sqlparse is configured before
any SQL parsing occurs. Inside a virtualenv or conda environment, this module also
auto-installs the .pth file on first import so subprocess dbt execution is
configured. Outside one it changes only the current process, writes nothing,
and logs a warning; run scripts/install_sqlparse_fix.py to install the fix there.

See: https://discourse.getdbt.com/t/dbt-run-error-maximum-number-of-tokens-exceeded/20495
"""

import logging
import site
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

# Default limit that works for our complex SQL models
# 50,000 tokens is 5x the default 10,000 limit, sufficient for Year 2+ models
DEFAULT_MAX_GROUPING_TOKENS = 50000

# Content for the .pth file and config module
_PTH_CONFIG_CONTENT = '''"""Configure sqlparse token limits for large dbt models.

This module is automatically imported via sqlparse_config.pth when Python starts.
It configures sqlparse to handle models with >10,000 SQL tokens.

Auto-installed by: planalign_orchestrator.sqlparse_config
See: https://discourse.getdbt.com/t/dbt-run-error-maximum-number-of-tokens-exceeded/20495
"""
try:
    import sqlparse.engine.grouping
    sqlparse.engine.grouping.MAX_GROUPING_TOKENS = 50000
except (ImportError, AttributeError):
    pass  # Older sqlparse versions don't have this setting
'''

_PTH_FILE_CONTENT = """# Configure sqlparse token limits for large dbt models
# Auto-installed by planalign_orchestrator
import _sqlparse_config
"""

# Content for sitecustomize.py (more reliable on Windows than .pth files)
_SITECUSTOMIZE_CONTENT = """
# sqlparse token limit fix (auto-installed by planalign_orchestrator)
# See: https://discourse.getdbt.com/t/dbt-run-error-maximum-number-of-tokens-exceeded/20495
try:
    import sqlparse.engine.grouping
    sqlparse.engine.grouping.MAX_GROUPING_TOKENS = 50000
except (ImportError, AttributeError):
    pass
"""


def configure_sqlparse(max_tokens: int = DEFAULT_MAX_GROUPING_TOKENS) -> bool:
    """Configure sqlparse MAX_GROUPING_TOKENS limit.

    Args:
        max_tokens: Maximum number of tokens allowed during SQL grouping.
                   Default is 50,000 (5x the sqlparse default of 10,000).

    Returns:
        True if configuration was applied successfully, False otherwise.
        Returns False if sqlparse is not installed or doesn't have the
        MAX_GROUPING_TOKENS attribute (older versions).
    """
    try:
        import sqlparse.engine.grouping

        sqlparse.engine.grouping.MAX_GROUPING_TOKENS = max_tokens
        return True
    except (ImportError, AttributeError):
        # Older sqlparse versions don't have this setting
        return False


def get_current_limit() -> int | None:
    """Get the current sqlparse MAX_GROUPING_TOKENS limit.

    Returns:
        The current limit value, or None if sqlparse is not installed
        or doesn't have the MAX_GROUPING_TOKENS attribute.
    """
    try:
        import sqlparse.engine.grouping

        return getattr(sqlparse.engine.grouping, "MAX_GROUPING_TOKENS", None)
    except ImportError:
        return None


def is_configured() -> bool:
    """Check if sqlparse is configured with our custom token limit.

    Returns:
        True if MAX_GROUPING_TOKENS is set to at least DEFAULT_MAX_GROUPING_TOKENS,
        False otherwise.
    """
    current = get_current_limit()
    return current is not None and current >= DEFAULT_MAX_GROUPING_TOKENS


def in_isolated_environment() -> bool:
    """Whether this interpreter runs in a virtualenv or a conda environment."""
    return sys.prefix != sys.base_prefix or (Path(sys.prefix) / "conda-meta").is_dir()


_warned_outside_isolated_environment = False


def _outside_isolated_environment(silent: bool) -> bool:
    """True when site-packages belongs to a shared interpreter and is not written.

    Logs a warning once per process: without the fix, dbt subprocesses fail on
    models over sqlparse's default token limit.
    """
    global _warned_outside_isolated_environment
    if in_isolated_environment():
        return False
    if not silent and not _warned_outside_isolated_environment:
        _warned_outside_isolated_environment = True
        logger.warning(
            "No virtualenv or conda environment is active, so the sqlparse "
            "token limit is set for this process only. Run "
            "scripts/install_sqlparse_fix.py to configure dbt subprocesses."
        )
    return True


def is_pth_installed() -> bool:
    """Check if the .pth file is installed in site-packages.

    Returns:
        True if sqlparse_config.pth exists in any site-packages directory.
    """
    for sp in site.getsitepackages():
        pth_path = Path(sp) / "sqlparse_config.pth"
        if pth_path.exists():
            return True
    return False


def is_sitecustomize_configured() -> bool:
    """Check if sitecustomize.py has our sqlparse fix.

    Returns:
        True if sitecustomize.py exists and contains our MAX_GROUPING_TOKENS fix.
    """
    for sp in site.getsitepackages():
        sc_path = Path(sp) / "sitecustomize.py"
        if sc_path.exists():
            try:
                content = sc_path.read_text()
                if "MAX_GROUPING_TOKENS = 50000" in content:
                    return True
            except OSError:
                continue
    return False


def ensure_sitecustomize_installed(silent: bool = False) -> bool:
    """Install sqlparse fix via sitecustomize.py (more reliable on Windows).

    sitecustomize.py is automatically imported by Python on startup, making it
    more reliable than .pth files on Windows where .pth import statements
    may not be executed.

    Args:
        silent: If True, don't print any messages.

    Returns:
        True if fix is installed (or was just installed), False if installation
        failed or no virtualenv or conda environment is active (nothing
        is written outside one; scripts/install_sqlparse_fix.py does that).
    """
    if is_sitecustomize_configured():
        return True
    if _outside_isolated_environment(silent):
        return False

    for sp in site.getsitepackages():
        sp_path = Path(sp)
        if sp_path.exists() and sp_path.is_dir():
            try:
                sc_path = sp_path / "sitecustomize.py"
                if sc_path.exists():
                    # Append to existing sitecustomize.py
                    existing = sc_path.read_text()
                    # Don't add if already present (double-check)
                    if "MAX_GROUPING_TOKENS = 50000" not in existing:
                        sc_path.write_text(existing + "\n" + _SITECUSTOMIZE_CONTENT)
                else:
                    # Create new sitecustomize.py
                    sc_path.write_text(_SITECUSTOMIZE_CONTENT.lstrip())

                if not silent:
                    logger.info(
                        "Auto-installed sqlparse fix to %s. "
                        "Restart your Python interpreter for subprocess dbt to use the fix.",
                        sc_path,
                    )
                return True
            except OSError:
                continue

    return False


def ensure_pth_installed(silent: bool = False) -> bool:
    """Ensure the .pth file is installed for subprocess sqlparse configuration.

    This function auto-installs the .pth file if it doesn't exist, making
    the sqlparse configuration automatic for dbt subprocess execution.

    Args:
        silent: If True, don't print any messages.

    Returns:
        True if .pth is installed (or was just installed), False if installation
        failed or no virtualenv or conda environment is active (nothing
        is written outside one; scripts/install_sqlparse_fix.py does that).
    """
    if is_pth_installed():
        return True
    if _outside_isolated_environment(silent):
        return False

    # Try to install to site-packages
    for sp in site.getsitepackages():
        sp_path = Path(sp)
        if sp_path.exists() and sp_path.is_dir():
            try:
                # Write the config module
                config_path = sp_path / "_sqlparse_config.py"
                config_path.write_text(_PTH_CONFIG_CONTENT)

                # Write the .pth file
                pth_path = sp_path / "sqlparse_config.pth"
                pth_path.write_text(_PTH_FILE_CONTENT)

                if not silent:
                    logger.info(
                        "Auto-installed sqlparse fix to %s. "
                        "Restart your Python interpreter for subprocess dbt to use the fix.",
                        sp_path,
                    )
                return True
            except OSError:
                continue

    return False


# Apply configuration at import time (for in-process dbt)
_configured = configure_sqlparse()

# Auto-install for subprocess dbt
# On Windows, use sitecustomize.py (more reliable than .pth files)
# On other platforms, use .pth file (standard approach)
if sys.platform == "win32":
    _subprocess_configured = ensure_sitecustomize_installed(
        silent=is_sitecustomize_configured()
    )
else:
    _pth_installed = ensure_pth_installed(silent=is_pth_installed())
