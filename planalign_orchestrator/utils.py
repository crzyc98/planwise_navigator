#!/usr/bin/env python3
"""
Utility helpers for the Navigator Orchestrator.

Includes:
- ExecutionMutex: simple file-based mutex to prevent concurrent runs
- DatabaseConnectionManager: DuckDB connection/transaction helpers with retry
- time_block: context manager for timing code blocks
"""

from __future__ import annotations

import atexit
import logging
import os
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Callable, Dict, Generator, Optional, Set, TypeVar

import duckdb

from planalign_core.duckdb_access import (
    BOUNDED_READ_CONFIG,
    ConfigValue,
    connect_locked,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")


def _process_exists(pid: int) -> bool:
    """Whether ``pid`` is a live process on this host."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


class ExecutionMutex:
    """File-based mutex to prevent concurrent simulation runs.

    This mirrors the existing behavior from `shared_utils.ExecutionMutex` to keep
    compatibility while enabling local consumption from the orchestrator package.
    """

    def __init__(
        self,
        lock_name: str = "simulation_execution",
        lock_dir: Optional[Path] = None,
    ):
        """Create a mutex identified by ``lock_name``.

        Args:
            lock_name: Identifier for the lock file.
            lock_dir: Directory to anchor the lock file in. Defaults to the
                process CWD for backward compatibility. Callers whose lock
                identity is derived from a resource path (e.g. a database
                file) should pass that resource's own directory so the
                lock is visible to other processes regardless of their CWD.
        """
        self.lock_file = (lock_dir or Path(".")) / f".{lock_name}.lock"
        self.acquired = False
        self._atexit_registered = False

    def acquire(self, timeout: int = 30) -> bool:
        start_time = time.time()
        while time.time() - start_time < timeout:
            try:
                if self._try_create_lock():
                    return True
                # Remove a stale lock: its holder died (e.g. a cancelled Studio
                # job killed mid-initialization), or it is older than 1 hour.
                if self.lock_file.exists() and (
                    self._holder_is_dead()
                    or time.time() - self.lock_file.stat().st_mtime > 3600
                ):
                    logger.warning("Removing stale lock file")
                    self.lock_file.unlink()
                    continue
                # Otherwise wait and retry
                time.sleep(2)
            except FileNotFoundError:
                # Lock vanished between exists() and stat()/unlink(): retry.
                continue
            except Exception as e:  # pragma: no cover - defensive
                logger.error("Error acquiring lock: %s", e)
                return False
        logger.error("Failed to acquire execution lock after %d seconds", timeout)
        return False

    def _holder_is_dead(self) -> bool:
        """True when the lock names a process that no longer exists here."""
        try:
            text = self.lock_file.read_text(encoding="utf-8")
        except (FileNotFoundError, OSError):
            return False
        for line in text.splitlines():
            if line.startswith("pid:"):
                try:
                    pid = int(line.split(":", 1)[1])
                except ValueError:
                    return False
                return not _process_exists(pid)
        return False

    def _try_create_lock(self) -> bool:
        """Atomically create the lock file (O_EXCL); False if already held."""
        try:
            with open(self.lock_file, "x") as f:
                f.write(f"pid:{os.getpid()}\n")
                f.write(f"timestamp:{time.time()}\n")
        except FileExistsError:
            return False
        self.acquired = True
        if not self._atexit_registered:
            atexit.register(self.release)
            self._atexit_registered = True
        return True

    def release(self) -> None:
        if self.acquired and self.lock_file.exists():
            try:
                self.lock_file.unlink()
            except Exception as e:  # pragma: no cover - defensive
                logger.warning("Could not remove lock file: %s", e)
            finally:
                self.acquired = False

    def __enter__(self) -> "ExecutionMutex":
        if not self.acquire():
            raise RuntimeError("Could not acquire execution lock")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()


class DatabaseConnectionPool:
    """Thread-safe connection pool for DuckDB with deterministic execution support.

    Maintains a pool of reusable connections to avoid the overhead of creating
    new connections for every database operation (~10-50ms per connection).

    Features:
    - Thread-safe checkout/checkin with Lock
    - Deterministic mode support (PRAGMA threads=1) for reproducibility
    - Context manager pattern for automatic cleanup
    - Graceful pool exhaustion handling
    """

    def __init__(
        self,
        db_path: Path,
        pool_size: int = 1,
        deterministic: bool = True,
        read_only: bool = False,
    ):
        """Initialize connection pool.

        Args:
            db_path: Path to DuckDB database file
            pool_size: Maximum number of connections to maintain (default: 1)
                      E079 Performance Fix: Reduced from 5 to 1 because sequential
                      pipeline execution doesn't benefit from pooling (only adds overhead)
            deterministic: If True, configure connections for deterministic behavior
            read_only: If True, open connections read-only. DuckDB allows
                concurrent read-only connections to the same file from other
                processes; a read-write connection takes an exclusive lock
                that blocks everything else (queries, promotion checks) for
                as long as the pool stays open. Use for read-only workloads
                (e.g. exporting results) that run alongside other access.
        """
        self.db_path = db_path
        self.pool_size = pool_size
        self.deterministic = deterministic
        self.read_only = read_only
        self._pool: Dict[str, duckdb.DuckDBPyConnection] = {}
        self._lock = Lock()
        self._in_use: Set[str] = set()

    def _create_connection(self, thread_id: str) -> duckdb.DuckDBPyConnection:
        """Create a new connection with proper configuration.

        Args:
            thread_id: Thread identifier for connection tracking

        Returns:
            Configured DuckDB connection
        """
        if self.read_only:
            return self._create_locked_read_connection()
        conn = duckdb.connect(str(self.db_path), read_only=self.read_only)

        if self.deterministic:
            # DETERMINISM FIX: Configure connection for reproducible results
            try:
                # Set deterministic threading and memory settings
                conn.execute("PRAGMA threads=1")  # Force single-threaded execution
                conn.execute(
                    "PRAGMA enable_external_access=false"
                )  # Disable external access
                conn.execute("PRAGMA preserve_insertion_order=true")  # Preserve order
                conn.execute("PRAGMA memory_limit='1GB'")  # Conservative limit

                if thread_id:
                    # Set a deterministic seed based on thread ID for any internal RNG
                    import hashlib

                    int(hashlib.sha256(thread_id.encode()).hexdigest()[:8], 16) % (
                        2**31
                    )
                    # Note: DuckDB doesn't have a direct seed setting, but this prepares for future use

            except Exception as e:
                # Pragma settings may not be available in all DuckDB versions
                logger.warning("Could not set deterministic database settings: %s", e)

        return conn

    def _create_locked_read_connection(self) -> duckdb.DuckDBPyConnection:
        """A read-only connection that cannot reach files or the network.

        Read-only pools read databases this process did not write (Studio's
        run export, batch ensemble workbooks), so external access is off and
        the settings locked. A locked connection rejects PRAGMAs, so
        ``deterministic=True`` applies ``BOUNDED_READ_CONFIG`` (one thread,
        insertion order, 1GB memory) when connecting instead.

        DuckDB refuses connections to one file with different settings in one
        process, so a deterministic read-only pool cannot share its file with
        the API's locked readers (``open_result_database``). Its API caller,
        the run's Excel export, runs in a spawned worker where the pool and the
        exporter (see ``read_only_extra_config``) are the only readers.
        """
        return connect_locked(self.db_path, extra_config=self.read_only_extra_config)

    @property
    def read_only_extra_config(self) -> Optional[Dict[str, ConfigValue]]:
        """Settings this pool's read-only connections add to the locked ones."""
        if self.read_only and self.deterministic:
            return dict(BOUNDED_READ_CONFIG)
        return None

    @contextmanager
    def get_connection(
        self, thread_id: Optional[str] = None
    ) -> Generator[duckdb.DuckDBPyConnection, None, None]:
        """Context manager for connection checkout/checkin.

        Usage:
            with pool.get_connection(thread_id='worker_1') as conn:
                result = conn.execute("SELECT COUNT(*) FROM table").fetchall()

        Args:
            thread_id: Optional thread identifier for connection affinity

        Yields:
            DuckDB connection from pool

        Raises:
            RuntimeError: If connection pool is exhausted
        """
        thread_id = thread_id or "main"
        conn = None

        # Checkout connection from pool
        with self._lock:
            # Reuse existing connection for this thread if available
            if thread_id in self._pool and thread_id not in self._in_use:
                conn = self._pool[thread_id]
                self._in_use.add(thread_id)
            else:
                # Create new connection if pool not full
                if len(self._pool) < self.pool_size:
                    conn = self._create_connection(thread_id)
                    self._pool[thread_id] = conn
                    self._in_use.add(thread_id)
                else:
                    # Try to find an available connection
                    available_threads = set(self._pool.keys()) - self._in_use
                    if available_threads:
                        thread_id = available_threads.pop()
                        conn = self._pool[thread_id]
                        self._in_use.add(thread_id)
                    else:
                        raise RuntimeError(
                            f"Connection pool exhausted (size={self.pool_size}). "
                            "All connections are in use."
                        )

        try:
            yield conn
        finally:
            # Return connection to pool
            with self._lock:
                self._in_use.discard(thread_id)

    def close_all(self) -> None:
        """Close all connections in pool and clear pool state."""
        with self._lock:
            for conn in self._pool.values():
                try:
                    conn.close()
                except Exception as e:
                    logger.warning("Error closing connection: %s", e)
            self._pool.clear()
            self._in_use.clear()


class DatabaseConnectionManager:
    """Database connection manager using connection pool for performance.

    Uses DatabaseConnectionPool to reuse connections and avoid the overhead
    of creating new connections for every operation (~10-50ms per connection).

    Notes:
    - Thread-safe connection pooling with automatic cleanup
    - Maintains deterministic mode for reproducible results
    - Context manager pattern for safe connection handling
    """

    def __init__(
        self,
        db_path: Optional[Path] = None,
        deterministic: bool = True,
        read_only: bool = False,
    ):
        """Initialize DatabaseConnectionManager with connection pool.

        Args:
            db_path: Path to the database file. Defaults to ``get_database_path()``
            deterministic: If True, configure connections for deterministic behavior
            read_only: If True, open read-only connections that can coexist with
                other processes' access to the same file instead of taking an
                exclusive lock. See ``DatabaseConnectionPool``.
        """
        if db_path is None:
            from planalign_orchestrator.config import get_database_path

            db_path = get_database_path()
        self.db_path = db_path
        self.deterministic = deterministic
        self._pool = DatabaseConnectionPool(
            db_path=self.db_path,
            pool_size=5,
            deterministic=deterministic,
            read_only=read_only,
        )
        # Register cleanup at exit to ensure connections are closed
        atexit.register(self.close_all)

    def __enter__(self) -> "DatabaseConnectionManager":
        return self

    @property
    def read_only_extra_config(self) -> Optional[Dict[str, ConfigValue]]:
        """Settings to use for any other read-only connection to this pool's file."""
        return self._pool.read_only_extra_config

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        # Release the pool's connections deterministically on scope exit so a
        # long-lived process (e.g. the Studio API) does not hold open read-write
        # connections that block a later read-only connection to the same file.
        self.close_all()

    @contextmanager
    def get_connection(
        self, *, deterministic: Optional[bool] = None, thread_id: Optional[str] = None
    ) -> Generator[duckdb.DuckDBPyConnection, None, None]:
        """Get a connection from the pool.

        Args:
            deterministic: Ignored (set at pool initialization)
            thread_id: Optional thread identifier for connection affinity

        Yields:
            DuckDB connection from pool
        """
        # Note: deterministic parameter ignored after pool initialization
        # To change deterministic mode, create new ConnectionManager
        with self._pool.get_connection(thread_id=thread_id) as conn:
            yield conn

    @contextmanager
    def transaction(
        self, *, deterministic: bool = False, thread_id: Optional[str] = None
    ) -> Generator[duckdb.DuckDBPyConnection, None, None]:
        """Create a database transaction context using pooled connection.

        Args:
            deterministic: Ignored (set at pool initialization)
            thread_id: Optional thread identifier for connection affinity

        Yields:
            DuckDB connection with active transaction
        """
        with self._pool.get_connection(thread_id=thread_id) as conn:
            try:
                conn.begin()  # Start explicit transaction
                yield conn
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    # Rollback might fail if no transaction is active
                    pass
                raise

    def execute_with_retry(
        self,
        fn: Callable[[duckdb.DuckDBPyConnection], T],
        *,
        retries: int = 3,
        backoff_seconds: float = 0.5,
        deterministic: bool = False,
        thread_id: Optional[str] = None,
    ) -> T:
        """Execute a function against a connection with simple retry logic.

        Args:
            fn: Function to execute with database connection
            retries: Maximum number of retry attempts
            backoff_seconds: Base backoff time between retries
            deterministic: If True, use deterministic connection configuration
            thread_id: Optional thread identifier for connection isolation

        Returns:
            Result from the executed function
        """
        attempt = 0
        last_exc: Optional[Exception] = None
        while attempt <= retries:
            try:
                with self.transaction(
                    deterministic=deterministic, thread_id=thread_id
                ) as conn:
                    return fn(conn)
            except Exception as e:  # pragma: no cover - external IO
                last_exc = e
                if attempt == retries:
                    break
                # DETERMINISM FIX: Use deterministic backoff in deterministic mode
                if deterministic:
                    # Use fixed backoff for deterministic behavior
                    sleep_time = backoff_seconds * (2**attempt)
                else:
                    # Add jitter for normal operation
                    import secrets

                    sleep_time = (
                        backoff_seconds
                        * (2**attempt)
                        * (0.5 + secrets.SystemRandom().random() * 0.5)
                    )
                time.sleep(sleep_time)
                attempt += 1
        assert last_exc is not None
        raise last_exc

    def close_all(self) -> None:
        """Close all connections in the pool.

        Should be called during cleanup to release database connections.
        """
        self._pool.close_all()


@contextmanager
def time_block(label: str) -> Generator[None, None, None]:
    """Measure execution time of a block.

    Example:
        with time_block("load_year"):
            run_load()
    """
    start = time.perf_counter()
    try:
        yield
    finally:
        dur = (time.perf_counter() - start) * 1000
        logger.debug("%s: %.1f ms", label, dur)
