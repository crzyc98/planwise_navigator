#!/usr/bin/env python3
"""
Dbt command orchestration utilities.

Provides a `DbtRunner` with:
- Clean command execution interface with var injection
- Streaming output support
- Error classification and retry with exponential backoff
- Parallel model execution
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import subprocess
import time
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    TYPE_CHECKING,
    Tuple,
)

from planalign_core.process_security import scrub_child_env

from .config.dbt_var_validation import validate_dbt_vars
from .dbt_executable import find_dbt_executable
from .exceptions import ConfigurationError

if TYPE_CHECKING:
    from .construction.signature import WorkSchedule

logger = logging.getLogger(__name__)

# The repo profile reads DATABASE_PATH. Pinning it keeps dbt from silently
# falling back to ~/.dbt/profiles.yml (and another database) whenever its
# working directory lacks a profiles.yml, e.g. Studio's per-run overlays.
REPO_PROFILES_DIR = Path(__file__).resolve().parents[1] / "dbt"

# Import parallel execution components (lazy import to avoid circular dependencies)
try:
    from .parallel_execution_engine import (
        ParallelExecutionEngine,
        ExecutionContext,
        ExecutionResult,
    )
    from .model_dependency_analyzer import ModelDependencyAnalyzer

    PARALLEL_EXECUTION_AVAILABLE = True
except ImportError:
    PARALLEL_EXECUTION_AVAILABLE = False


@dataclass
class DbtResult:
    success: bool
    stdout: str
    stderr: str
    execution_time: float
    return_code: int
    command: List[str]


class DbtError(Exception):
    """Base exception for dbt-related errors."""


class DbtCompilationError(DbtError):
    """Error during dbt compilation phase."""


class DbtExecutionError(DbtError):
    """Error during dbt execution phase."""


class DbtTransientError(DbtExecutionError):
    """Retryable database lock or transaction conflict."""


class DbtDataQualityError(DbtError):
    """Error due to data quality test failures."""


_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
_DBT_ERROR_STARTS = (
    "runtime error in model ",
    "database error in model ",
    "compilation error in model ",
    "failure in model ",
)
_DBT_ERROR_STOPS = (
    "compiled code at ",
    "done. pass=",
    "finished running ",
    "completed with ",
)
_TRANSIENT_DB_ERROR_MARKERS = (
    "could not set lock",
    "conflicting lock is held",
    "lock conflict",
    "transaction conflict",
    "transactioncontext error: conflict",
    "conflict on update",
)


def _vars_json_value(value: Any) -> str:
    """One value as JSON; floats in exponent form keep a decimal point."""
    if isinstance(value, Mapping):
        items = (
            f"{json.dumps(key)}: {_vars_json_value(item)}"
            for key, item in value.items()
        )
        return "{" + ", ".join(items) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_vars_json_value(item) for item in value) + "]"
    if isinstance(value, float) and math.isfinite(value):
        text = repr(value)
        mantissa, marker, exponent = text.partition("e")
        if marker and "." not in mantissa:
            # dbt reads --vars as YAML 1.1, where 1e-05 is text but 1.0e-05 a number.
            return f"{mantissa}.0e{exponent}"
        return text
    return json.dumps(value)


def dbt_vars_json(variables: Mapping[str, Any]) -> str:
    """``variables`` as the JSON text dbt's ``--vars`` reads back unchanged."""
    return _vars_json_value(variables)


def extract_dbt_output_failure_detail(stdout: str, stderr: str) -> str:
    """Return the actionable dbt error block from captured process output."""
    combined = "\n".join(part for part in (stdout or "", stderr or "") if part)
    lines = [
        _ANSI_ESCAPE.sub("", line).strip()
        for line in combined.splitlines()
        if line.strip()
    ]
    start_indexes = [
        index
        for index, line in enumerate(lines)
        if any(marker in line.lower() for marker in _DBT_ERROR_STARTS)
    ]
    if not start_indexes:
        return ""

    detail_lines: List[str] = []
    for line in lines[start_indexes[-1] :]:
        normalized = line.lower()
        if detail_lines and any(marker in normalized for marker in _DBT_ERROR_STOPS):
            break
        detail_lines.append(line)
        if len(" ".join(detail_lines)) >= 1200:
            break
    return " ".join(detail_lines)[:1200]


def extract_dbt_failure_detail(
    working_dir: Path | str, *, target_path: Path | str | None = None
) -> str:
    """Extract failing node names and their error messages from run_results.json.

    dbt records per-node results — including the actual SQL/runtime error text —
    in ``target/run_results.json`` even when stdout only shows a summary line
    (e.g. ``Done. PASS=0 WARN=0 ERROR=1``). Streaming mode also folds stderr into
    stdout, so the real cause is frequently absent from the captured streams.
    Parsing run_results.json lets us surface the failing node + its error instead
    of an empty diagnostic tail.

    ``target_path`` names the artifacts directory when the caller has moved it
    off the project default — parallel workers each get their own, so reading
    the shared ``<working_dir>/target`` would attribute another scenario's
    failure to this one.

    Returns a single-line summary like ``model.proj.dim_x: <error>`` (multiple
    failures joined by `` | ``), or an empty string when no detail is available.
    """
    artifacts_dir = (
        Path(target_path) if target_path is not None else Path(working_dir) / "target"
    )
    results_path = artifacts_dir / "run_results.json"
    if not results_path.exists():
        return ""
    try:
        data = json.loads(results_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""

    failures: List[str] = []
    for result in data.get("results", []):
        status = str(result.get("status", "")).lower()
        if status not in ("error", "fail", "runtime error"):
            continue
        node = result.get("unique_id") or "unknown_node"
        message = str(result.get("message") or "").strip().replace("\n", " ")
        failures.append(f"{node}: {message}" if message else node)
    return " | ".join(failures)


def classify_dbt_error(
    stdout: str,
    stderr: str,
    return_code: int,
    failure_detail: str = "",
) -> DbtError:
    """Classify dbt error based on output and return code.

    ``failure_detail`` is the per-node failure text extracted from
    ``target/run_results.json`` (failing node name + actual dbt error). When
    present it is appended to the message so the operator sees the real cause
    instead of an empty ``Tail:``.
    """
    combined_lower = "\n".join((stdout or "", stderr or "")).lower()
    failure_detail = failure_detail or extract_dbt_output_failure_detail(stdout, stderr)
    detail = f" Detail: {failure_detail}" if failure_detail else ""

    if "compilation error" in combined_lower:
        return DbtCompilationError(f"Model compilation failed.{detail}".rstrip())
    if any(
        marker in f"{combined_lower}\n{failure_detail.lower()}"
        for marker in _TRANSIENT_DB_ERROR_MARKERS
    ):
        if not detail:
            detail = f" Detail: {combined_lower.strip()[-400:]}"
        return DbtTransientError(f"Database execution failed.{detail}".rstrip())
    if any(
        marker in combined_lower
        for marker in ("database error", "runtime error in model", "operationalerror")
    ):
        return DbtExecutionError(f"Database execution failed.{detail}".rstrip())
    if "test failed" in combined_lower or "failing tests" in combined_lower:
        return DbtDataQualityError(f"Data quality tests failed.{detail}".rstrip())

    # Generic fallback: prefer the structured per-node failure detail; otherwise
    # fall back to a combined stdout/stderr tail (streaming folds stderr into
    # stdout, so include both).
    if failure_detail:
        return DbtError(f"dbt error (code {return_code}). {failure_detail}")
    combined = "\n".join(
        part for part in ((stdout or ""), (stderr or "")) if part.strip()
    )
    tail = combined.strip()[-400:]
    return DbtError(f"Unknown dbt error (code {return_code}). Tail: {tail}")


def retry_with_backoff(
    func: Callable[[], DbtResult],
    *,
    max_attempts: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 60.0,
    backoff_factor: float = 2.0,
    retry_on: Tuple[type[Exception], ...] = (DbtTransientError,),
) -> DbtResult:
    """Execute function with exponential backoff retry logic."""
    attempt = 0
    while True:
        try:
            return func()
        except retry_on:
            if attempt >= max_attempts - 1:
                raise
            delay = min(base_delay * (backoff_factor**attempt), max_delay)
            jitter = secrets.SystemRandom().uniform(0, 0.1) * delay
            time.sleep(delay + jitter)
            attempt += 1


class DbtRunner:
    def __init__(
        self,
        working_dir: Path = Path("dbt"),
        threads: int = 1,
        executable: str = "dbt",
        *,
        verbose: bool = False,
        database_path: Optional[str] = None,
        project_dir: Optional[Path] = None,
        threading_enabled: bool = True,
        threading_mode: str = "selective",
        enable_model_parallelization: bool = False,
        model_parallelization_max_workers: int = 4,
        model_parallelization_memory_limit_mb: float = 4000.0,
        db_manager: Optional[Any] = None,
        dbt_artifacts_dir: Optional[Path] = None,
    ):
        self.working_dir = working_dir
        self.threads = threads
        self.executable = executable
        self._resolved_executable: Optional[str] = None
        self.verbose = verbose
        self.database_path = database_path
        self.project_dir = project_dir
        # dbt writes target/ and logs/ inside the project dir. Concurrent runs
        # sharing one project dir would overwrite each other's run_results.json
        # and interleave logs, so parallel workers pass their own directory
        # here; None keeps the dbt defaults for every serial caller.
        self.dbt_artifacts_dir = (
            Path(dbt_artifacts_dir).absolute() if dbt_artifacts_dir else None
        )
        self.threading_enabled = threading_enabled
        self.threading_mode = threading_mode
        self.db_manager = db_manager
        self._work_schedule: Optional[WorkSchedule] = None
        self._schedule_runner_kind = "dbt"
        self._schedule_stage: Optional[str] = None
        self._schedule_year: Optional[int] = None

        # Model-level parallelization settings
        self.enable_model_parallelization = enable_model_parallelization
        self.model_parallelization_max_workers = model_parallelization_max_workers
        self.model_parallelization_memory_limit_mb = (
            model_parallelization_memory_limit_mb
        )

        # Initialize parallel execution engine if enabled and available
        self._parallel_engine: Optional[ParallelExecutionEngine] = None
        self._dependency_analyzer: Optional[ModelDependencyAnalyzer] = None

        if enable_model_parallelization and PARALLEL_EXECUTION_AVAILABLE:
            try:
                self._dependency_analyzer = ModelDependencyAnalyzer(working_dir)
                self._parallel_engine = ParallelExecutionEngine(
                    dbt_runner=self,
                    dependency_analyzer=self._dependency_analyzer,
                    max_workers=model_parallelization_max_workers,
                    memory_limit_mb=model_parallelization_memory_limit_mb,
                    verbose=verbose,
                )
                logger.debug("Model-level parallelization engine initialized")
            except Exception as e:
                logger.warning(
                    "Failed to initialize parallel execution engine: %s. "
                    "Falling back to standard dbt threading",
                    e,
                )
                self._parallel_engine = None
                self._dependency_analyzer = None

        # Validate thread count on initialization
        self._validate_thread_count(threads)

        threading_status = "enabled" if threading_enabled else "disabled"
        parallel_status = "enabled" if self._parallel_engine else "disabled"
        logger.debug(
            "DbtRunner initialized: dbt threads=%d (%s, mode=%s), "
            "model parallelization=%s",
            threads,
            threading_status,
            threading_mode,
            parallel_status,
        )
        if self._parallel_engine:
            logger.debug(
                "Parallel engine config: max_workers=%d, memory_limit=%sMB",
                model_parallelization_max_workers,
                model_parallelization_memory_limit_mb,
            )

    def _validate_thread_count(self, thread_count: int) -> None:
        """Validate thread count with appropriate error messages"""
        if thread_count < 1:
            raise ValueError("thread_count must be at least 1")
        if thread_count > 16:
            raise ValueError("thread_count cannot exceed 16 (hardware limitation)")

        # Log performance guidance
        if thread_count > 8:
            logger.warning(
                "High thread count (%d): Monitor memory usage and consider "
                "reducing if experiencing stability issues",
                thread_count,
            )
        elif thread_count > 4:
            logger.debug(
                "Multi-threading enabled (%d threads): Expected 20-30%% "
                "performance improvement",
                thread_count,
            )

    def update_thread_count(self, new_thread_count: int) -> None:
        """Update thread count dynamically with validation"""
        self._validate_thread_count(new_thread_count)
        old_threads = self.threads
        self.threads = new_thread_count

        logger.debug("Thread count updated: %d -> %d", old_threads, new_thread_count)

    def get_thread_utilization_info(self) -> Dict[str, Any]:
        """Get current thread configuration and utilization info"""
        return {
            "thread_count": self.threads,
            "threading_enabled": self.threading_enabled,
            "threading_mode": self.threading_mode,
            "single_threaded_fallback": self.threads == 1,
        }

    @property
    def target_path(self) -> Path:
        """Directory dbt writes compiled artifacts and run_results.json to."""
        if self.dbt_artifacts_dir is not None:
            return self.dbt_artifacts_dir / "target"
        return Path(self.working_dir) / "target"

    @property
    def log_path(self) -> Path:
        """Directory dbt writes dbt.log to."""
        if self.dbt_artifacts_dir is not None:
            return self.dbt_artifacts_dir / "logs"
        return Path(self.working_dir) / "logs"

    def _build_command(
        self,
        command_args: Sequence[str],
        *,
        simulation_year: Optional[int] = None,
        dbt_vars: Optional[Dict[str, Any]] = None,
        threads: Optional[int] = None,
    ) -> List[str]:
        executable = self.executable
        if executable == "dbt":
            if self._resolved_executable is None:
                resolved = find_dbt_executable()
                if resolved is None:
                    raise DbtExecutionError(
                        "dbt executable was not found on PATH or beside the running Python"
                    )
                self._resolved_executable = resolved
            executable = self._resolved_executable
        cmd: List[str] = [executable, *command_args]
        # dbt 1.8's CLI only accepts --project-dir after the subcommand.
        if self.project_dir is not None:
            cmd.extend(["--project-dir", str(self.project_dir)])

        vars_dict: Dict[str, Any] = {}
        if simulation_year is not None:
            vars_dict["simulation_year"] = simulation_year
        if dbt_vars:
            vars_dict.update(dbt_vars)
        if vars_dict:
            var_errors = validate_dbt_vars(vars_dict)
            if var_errors:
                details = "; ".join(
                    f"{error['field']}: {error['message']}" for error in var_errors
                )
                raise ConfigurationError(f"Invalid dbt variables: {details}")
            vars_json = dbt_vars_json(vars_dict)
            cmd.extend(["--vars", vars_json])
        # Attach threads if supported and not already present
        if "--threads" not in cmd and self.executable == "dbt":
            # Only add threads to commands that support it
            threads_supported_commands = [
                "run",
                "test",
                "build",
                "compile",
                "seed",
                "snapshot",
                "docs",
                "source",
                "freshness",
                "run-operation",
            ]
            if any(c in command_args for c in threads_supported_commands):
                # Use provided threads parameter or instance default
                effective_threads = threads or (
                    self.threads if self.threading_enabled else 1
                )
                cmd.extend(["--threads", str(effective_threads)])

        return cmd

    def execute_command(
        self,
        command_args: Sequence[str],
        *,
        description: str = "Running dbt command",
        simulation_year: Optional[int] = None,
        dbt_vars: Optional[Dict[str, Any]] = None,
        threads: Optional[int] = None,
        stream_output: bool = True,
        on_line: Optional[Callable[[str], None]] = None,
        retry: bool = True,
        max_attempts: int = 3,
        log_performance: bool = True,
    ) -> DbtResult:
        """Execute a dbt command with enhanced error handling and optional retry."""
        if self._work_schedule is not None:
            self._work_schedule.record(
                command=" ".join(str(part) for part in command_args),
                stage=self._schedule_stage,
                year=(
                    simulation_year
                    if simulation_year is not None
                    else self._schedule_year
                ),
                runner_kind=self._schedule_runner_kind,
            )

        def _run_once() -> DbtResult:
            return self._execute_once(
                command_args,
                description=description,
                simulation_year=simulation_year,
                dbt_vars=dbt_vars,
                threads=threads,
                stream_output=stream_output,
                on_line=on_line,
            )

        return self._execute_with_retry(
            _run_once, retry=retry, max_attempts=max_attempts
        )

    def configure_work_schedule(
        self, schedule: "WorkSchedule", *, runner_kind: str = "dbt"
    ) -> None:
        """Attach the per-run executed-work recorder."""
        self._work_schedule = schedule
        self._schedule_runner_kind = runner_kind

    def set_schedule_context(
        self, *, stage: Optional[str], year: Optional[int]
    ) -> None:
        """Attribute subsequent invocations to the active workflow context."""
        self._schedule_stage = stage
        self._schedule_year = year

    def _execute_with_retry(
        self,
        run_once: Callable[[], DbtResult],
        *,
        retry: bool,
        max_attempts: int,
    ) -> DbtResult:
        """Execute a dbt command, optionally wrapping with retry logic."""
        if not retry:
            return run_once()

        def _wrapped() -> DbtResult:
            res = run_once()
            if not res.success:
                failure_detail = extract_dbt_failure_detail(
                    self.working_dir, target_path=self.target_path
                )
                raise classify_dbt_error(
                    res.stdout, res.stderr, res.return_code, failure_detail
                )
            return res

        return retry_with_backoff(_wrapped, max_attempts=max_attempts)

    def _execute_once(
        self,
        command_args: Sequence[str],
        *,
        description: str,
        simulation_year: Optional[int],
        dbt_vars: Optional[Dict[str, Any]],
        threads: Optional[int],
        stream_output: bool,
        on_line: Optional[Callable[[str], None]],
    ) -> DbtResult:
        cmd = self._build_command(
            command_args,
            simulation_year=simulation_year,
            dbt_vars=dbt_vars,
            threads=threads,
        )

        start = time.perf_counter()

        # Close database connections before spawning dbt subprocess to prevent lock conflicts
        # DuckDB doesn't support concurrent connections from different processes
        if self.db_manager:
            try:
                self.db_manager.close_all()
            except Exception as e:
                logger.warning(
                    "Non-fatal: failed to close DB connections before dbt subprocess: %s",
                    e,
                )

        if os.environ.get("PLANALIGN_DBT_IN_PROCESS") == "1":
            from .dbt_in_process import invoke_dbt

            result = invoke_dbt(
                cmd,
                self.working_dir,
                self._build_subprocess_env(),
                start_ts=start,
            )
            # In-process output is buffered: callbacks receive lines after invoke.
            # Studio calibration supplies no callback and needs no live streaming.
            if stream_output and on_line:
                for line in result.stdout.splitlines():
                    on_line(line)
            return result

        if stream_output:
            return self._execute_with_streaming(cmd, on_line=on_line, start_ts=start)

        return self._run_subprocess(cmd, start_ts=start)

    def _build_subprocess_env(self) -> Dict[str, str]:
        """Build environment variables for subprocess execution.

        Pins DBT_PROFILES_DIR to the repo profile, disables dbt usage tracking,
        sets DATABASE_PATH (relative to working dir) and corporate network
        proxy/certificate settings when available.
        """
        import os

        env: Optional[Dict[str, str]] = None

        if (REPO_PROFILES_DIR / "profiles.yml").is_file():
            env = os.environ.copy()
            env["DBT_PROFILES_DIR"] = str(REPO_PROFILES_DIR)

        if self.dbt_artifacts_dir is not None:
            # dbt 1.8 honors these over the project defaults, which keeps the
            # position-sensitive --target-path/--log-path flags out of every
            # command we build.
            if env is None:
                env = os.environ.copy()
            env["DBT_TARGET_PATH"] = str(self.target_path)
            env["DBT_LOG_PATH"] = str(self.log_path)

        if self.database_path:
            if env is None:
                env = os.environ.copy()
            # For dbt running from /dbt directory, use relative path from dbt/ to database
            abs_db_path = Path(self.database_path).absolute()
            abs_working_dir = self.working_dir.absolute()
            try:
                relative_path = abs_db_path.relative_to(abs_working_dir)
                env["DATABASE_PATH"] = str(relative_path)
            except ValueError:
                # Fallback to absolute path if relative calculation fails
                env["DATABASE_PATH"] = str(abs_db_path)

        # Add corporate network environment variables if available
        try:
            from .network_utils import load_network_config

            config = load_network_config()
            if env is None:
                env = os.environ.copy()

            # Add proxy settings to environment
            if config.proxy.http_proxy:
                env["HTTP_PROXY"] = config.proxy.http_proxy
                env["http_proxy"] = config.proxy.http_proxy
            if config.proxy.https_proxy:
                env["HTTPS_PROXY"] = config.proxy.https_proxy
                env["https_proxy"] = config.proxy.https_proxy
            if config.proxy.no_proxy:
                env["NO_PROXY"] = ",".join(config.proxy.no_proxy)
                env["no_proxy"] = ",".join(config.proxy.no_proxy)

            # Add certificate settings
            if config.certificates.ca_bundle_path:
                env["REQUESTS_CA_BUNDLE"] = config.certificates.ca_bundle_path
                env["SSL_CERT_FILE"] = config.certificates.ca_bundle_path
                env["CURL_CA_BUNDLE"] = config.certificates.ca_bundle_path

        except ImportError:
            # Corporate network support not available, continue with standard env
            pass

        # Opt out of dbt's anonymous usage tracking (#971) so no run depends on
        # an outbound call. dbt applies DO_NOT_TRACK after every other source,
        # so it also overrides an inherited DBT_SEND_ANONYMOUS_USAGE_STATS.
        if env is None:
            env = os.environ.copy()
        env["DO_NOT_TRACK"] = "1"

        # dbt never needs the Studio API's credentials.
        return scrub_child_env(env)

    def _run_subprocess(self, cmd: List[str], *, start_ts: float) -> DbtResult:
        """Execute a dbt command as a subprocess (non-streaming mode)."""
        try:
            env = self._build_subprocess_env()

            # Use corporate network-aware subprocess if available
            try:
                from .network_utils import test_subprocess_with_proxy

                res = test_subprocess_with_proxy(
                    cmd,
                    env=env,
                    timeout=None,  # Use configured timeout from network settings
                    cwd=self.working_dir,
                )
            except ImportError:
                # Fallback to standard subprocess
                res = subprocess.run(
                    cmd,
                    cwd=self.working_dir,
                    check=False,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    env=env,
                )

        except Exception as e:
            raise DbtExecutionError(str(e))

        end = time.perf_counter()
        return DbtResult(
            success=res.returncode == 0,
            stdout=res.stdout or "",
            stderr=res.stderr or "",
            execution_time=end - start_ts,
            return_code=res.returncode,
            command=cmd,
        )

    def _execute_with_streaming(
        self,
        cmd: List[str],
        *,
        on_line: Optional[Callable[[str], None]] = None,
        start_ts: float,
    ) -> DbtResult:
        try:
            env = self._build_subprocess_env()

            process = subprocess.Popen(
                cmd,
                cwd=self.working_dir,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                universal_newlines=True,
                encoding="utf-8",
                env=env,
            )
        except Exception as e:
            raise DbtExecutionError(str(e))

        stdout_lines: List[str] = []
        if process.stdout is not None:
            for line in iter(process.stdout.readline, ""):
                stdout_lines.append(line)
                if on_line:
                    on_line(line.rstrip())
        process.wait()

        end = time.perf_counter()
        stdout = "".join(stdout_lines)
        return DbtResult(
            success=process.returncode == 0,
            stdout=stdout,
            stderr="",  # combined in stdout
            execution_time=end - start_ts,
            return_code=process.returncode or 0,
            command=cmd,
        )

    def run_model(self, model_name: str, **kwargs: Any) -> DbtResult:
        return self.execute_command(["run", "--select", model_name], **kwargs)

    def run_models(
        self,
        models: Sequence[str],
        *,
        parallel: bool = False,
        **kwargs: Any,
    ) -> List[DbtResult]:
        if not models:
            return []
        if parallel:
            select_arg = " ".join(models)
            res = self.execute_command(["run", "--select", select_arg], **kwargs)
            return [res]
        # Sequential (rare). Still use combined selection for single process by default
        select_arg = " ".join(models)
        res = self.execute_command(["run", "--select", select_arg], **kwargs)
        return [res]

    def run_models_with_smart_parallelization(
        self,
        models: List[str],
        *,
        stage_name: str = "unknown",
        simulation_year: int,
        dbt_vars: Optional[Dict[str, Any]] = None,
        enable_conditional_parallelization: bool = False,
        execution_id: Optional[str] = None,
    ) -> "ExecutionResult | Dict[str, Any]":
        """Run models with intelligent model-level parallelization.

        This method uses the parallel execution engine to analyze model dependencies
        and execute independent models concurrently while preserving sequential
        execution for state-dependent operations.

        Args:
            models: List of model names to execute
            stage_name: Name of the workflow stage (for logging)
            simulation_year: Simulation year for dbt vars
            dbt_vars: Additional dbt variables
            enable_conditional_parallelization: Allow parallelization of conditional models
            execution_id: Unique identifier for this execution

        Returns:
            ExecutionResult with comprehensive execution information
        """

        if not self._parallel_engine or not self.enable_model_parallelization:
            # Fallback to sequential execution
            return self._run_models_sequential_fallback(
                models, stage_name, simulation_year, dbt_vars or {}
            )

        # Refresh dependency analysis if needed
        try:
            if self._dependency_analyzer is not None:
                self._dependency_analyzer.analyze_dependencies(refresh_cache=False)
        except Exception as e:
            logger.warning(
                "Failed to analyze dependencies: %s. "
                "Falling back to sequential execution",
                e,
            )
            return self._run_models_sequential_fallback(
                models, stage_name, simulation_year, dbt_vars or {}
            )

        # Create execution context
        import uuid

        context = ExecutionContext(
            simulation_year=simulation_year,
            dbt_vars=dbt_vars or {},
            stage_name=stage_name,
            execution_id=execution_id or str(uuid.uuid4())[:8],
        )

        # Execute with parallelization
        return self._parallel_engine.execute_stage_with_parallelization(
            models,
            context,
            enable_conditional_parallelization=enable_conditional_parallelization,
        )

    def _run_models_sequential_fallback(
        self,
        models: List[str],
        stage_name: str,
        simulation_year: int,
        dbt_vars: Dict[str, Any],
    ) -> "ExecutionResult | Dict[str, Any]":
        """Fallback to sequential execution when parallelization is unavailable."""

        start_time = time.perf_counter()
        model_results = {}
        errors = []

        logger.debug("Sequential execution fallback for stage %s", stage_name)

        for model in models:
            try:
                result = self.execute_command(
                    ["run", "--select", model],
                    simulation_year=simulation_year,
                    dbt_vars=dbt_vars,
                    stream_output=True,
                )
                model_results[model] = result

                if not result.success:
                    errors.append(
                        f"Model {model} failed with code {result.return_code}"
                    )
                    break  # Stop on first failure

            except Exception as e:
                errors.append(f"Model {model} raised exception: {str(e)}")
                break

        execution_time = time.perf_counter() - start_time

        # Create ExecutionResult-compatible response
        if PARALLEL_EXECUTION_AVAILABLE:
            return ExecutionResult(
                success=len(errors) == 0,
                model_results=model_results,
                execution_time=execution_time,
                parallelism_achieved=1,
                resource_usage={},
                errors=errors,
            )
        else:
            # Fallback dict structure if ExecutionResult not available
            return {
                "success": len(errors) == 0,
                "model_results": model_results,
                "execution_time": execution_time,
                "parallelism_achieved": 1,
                "resource_usage": {},
                "errors": errors,
            }

    def get_parallelization_info(self) -> Dict[str, Any]:
        """Get information about model parallelization capabilities."""

        if not self._parallel_engine:
            return {
                "available": False,
                "reason": "Parallel execution engine not initialized",
                "fallback_mode": "sequential",
            }

        try:
            stats = self._parallel_engine.get_parallelization_statistics()
            return {
                "available": True,
                "statistics": stats,
                "configuration": {
                    "max_workers": self.model_parallelization_max_workers,
                    "memory_limit_mb": self.model_parallelization_memory_limit_mb,
                    "threading_mode": self.threading_mode,
                    "dbt_threads": self.threads,
                },
            }
        except Exception as e:
            return {
                "available": False,
                "reason": f"Error accessing parallelization engine: {e}",
                "fallback_mode": "sequential",
            }

    def validate_stage_for_parallelization(
        self, stage_models: List[str]
    ) -> Dict[str, Any]:
        """Validate whether a stage can benefit from parallelization."""

        if not self._parallel_engine:
            return {
                "parallelizable": False,
                "reason": "Parallel execution engine not available",
            }

        try:
            return self._parallel_engine.validate_stage_parallelization(stage_models)
        except Exception as e:
            return {"parallelizable": False, "reason": f"Validation error: {e}"}

    def enable_parallelization(
        self, max_workers: Optional[int] = None, memory_limit_mb: Optional[float] = None
    ) -> bool:
        """Enable model-level parallelization with optional parameter updates."""

        if not PARALLEL_EXECUTION_AVAILABLE:
            logger.warning(
                "Cannot enable parallelization: parallel execution components not available"
            )
            return False

        # Update parameters if provided
        if max_workers is not None:
            self.model_parallelization_max_workers = max_workers
        if memory_limit_mb is not None:
            self.model_parallelization_memory_limit_mb = memory_limit_mb

        # Initialize or reinitialize parallel engine
        try:
            if not self._dependency_analyzer:
                self._dependency_analyzer = ModelDependencyAnalyzer(self.working_dir)

            self._parallel_engine = ParallelExecutionEngine(
                dbt_runner=self,
                dependency_analyzer=self._dependency_analyzer,
                max_workers=self.model_parallelization_max_workers,
                memory_limit_mb=self.model_parallelization_memory_limit_mb,
                verbose=self.verbose,
            )

            self.enable_model_parallelization = True

            logger.info(
                "Model-level parallelization enabled: max_workers=%d, memory_limit=%sMB",
                self.model_parallelization_max_workers,
                self.model_parallelization_memory_limit_mb,
            )

            return True

        except Exception as e:
            logger.error("Failed to enable parallelization: %s", e)
            return False

    def disable_parallelization(self) -> None:
        """Disable model-level parallelization."""
        self.enable_model_parallelization = False
        self._parallel_engine = None

        logger.debug("Model-level parallelization disabled")

    def execute_command_with_threads(
        self, command_args: Sequence[str], threads: int, **kwargs: Any
    ) -> DbtResult:
        """Execute dbt command with explicit thread count (E068C)."""
        # Temporarily override thread count
        original_threads = self.threads
        self.threads = threads

        try:
            return self.execute_command(command_args, **kwargs)
        finally:
            # Restore original thread count
            self.threads = original_threads

    def run_models_by_tag(
        self,
        tag: str,
        simulation_year: int,
        threads: Optional[int] = None,
        **kwargs: Any,
    ) -> DbtResult:
        """Run all models with specified tag in parallel.

        Args:
            tag: dbt tag to select (e.g., 'EVENT_GENERATION', 'STATE_ACCUMULATION')
            simulation_year: Simulation year for dbt vars
            threads: Optional thread count override
            **kwargs: Additional arguments passed to execute_command

        Returns:
            DbtResult from the tag-based model execution
        """
        effective_threads = threads or self.threads

        logger.debug(
            "Running models with tag '%s' for year %d (threads=%d)",
            tag,
            simulation_year,
            effective_threads,
        )

        return self.execute_command(
            ["run", "--select", f"tag:{tag}"], simulation_year=simulation_year, **kwargs
        )

    def run_stage_models(
        self,
        stage: str,
        simulation_year: int,
        start_year: int,
        threads: Optional[int] = None,
        **kwargs: Any,
    ) -> List[DbtResult]:
        """Run the models defined for a workflow stage.

        The workflow definitions are the source of truth for stage membership.
        This helper intentionally does not translate stage names into dbt tags:
        tags are broader metadata selectors and can include models that are not
        part of the live pipeline stage.

        Args:
            stage: Workflow stage name (e.g., 'EVENT_GENERATION', 'STATE_ACCUMULATION')
            simulation_year: Simulation year for dbt vars
            start_year: First year of the simulation, used to resolve the
                year-specific workflow definition
            threads: Optional thread count override
            **kwargs: Additional arguments passed to execute_command

        Returns:
            List of DbtResult objects from stage execution
        """
        effective_threads = threads or self.threads

        logger.debug(
            "Running stage '%s' for year %d (threads=%d)",
            stage,
            simulation_year,
            effective_threads,
        )

        from .pipeline.workflow import WorkflowBuilder

        try:
            workflow_stage = next(
                workflow_stage
                for workflow_stage in WorkflowBuilder.build_year_workflow(
                    simulation_year, start_year
                )
                if workflow_stage.name.value.upper() == stage.upper()
            )
        except StopIteration:
            logger.warning("Unknown stage '%s', attempting as tag", stage)
            return [
                self.run_models_by_tag(
                    stage, simulation_year, threads=effective_threads, **kwargs
                )
            ]

        if not workflow_stage.models:
            return []

        result = self.execute_command(
            ["run", "--select", *workflow_stage.models],
            simulation_year=simulation_year,
            **kwargs,
        )
        return [result]
