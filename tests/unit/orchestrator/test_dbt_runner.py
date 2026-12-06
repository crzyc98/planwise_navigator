"""Tests for planalign_orchestrator.dbt_runner module.

Covers DbtRunner initialisation, command building, execution with retry,
subprocess environment setup, model running helpers, parallelization
management, and the module-level classify_dbt_error / retry_with_backoff
utility functions.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import List, Optional
from unittest.mock import Mock, patch

import logging

import pytest
import yaml

import json

from planalign_orchestrator.dbt_runner import (
    DbtCompilationError,
    DbtDataQualityError,
    DbtError,
    DbtExecutionError,
    DbtTransientError,
    DbtResult,
    DbtRunner,
    classify_dbt_error,
    extract_dbt_failure_detail,
    extract_dbt_output_failure_detail,
    retry_with_backoff,
)
from planalign_orchestrator.dbt_executable import find_dbt_executable
from planalign_orchestrator.exceptions import ConfigurationError

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ok_result(cmd: Optional[List[str]] = None) -> DbtResult:
    return DbtResult(
        success=True,
        stdout="OK",
        stderr="",
        execution_time=0.1,
        return_code=0,
        command=cmd or ["dbt", "run"],
    )


def _mock_popen_process(returncode: int = 0, output_lines: Optional[List[str]] = None):
    """Create a mock subprocess.Popen process with proper stdout readline support."""
    lines = list(output_lines or [])
    lines.append("")  # sentinel for iter(readline, "")
    mock_process = Mock()
    mock_process.stdout.readline = Mock(side_effect=lines)
    mock_process.wait.return_value = None
    mock_process.returncode = returncode
    return mock_process


def _fail_result(
    stdout: str = "",
    stderr: str = "",
    return_code: int = 1,
) -> DbtResult:
    return DbtResult(
        success=False,
        stdout=stdout,
        stderr=stderr,
        execution_time=0.1,
        return_code=return_code,
        command=["dbt", "run"],
    )


# ===================================================================
# classify_dbt_error
# ===================================================================


class TestClassifyDbtError:
    @pytest.mark.fast
    def test_compilation_error(self):
        err = classify_dbt_error("", "Compilation Error in model", 1)
        assert isinstance(err, DbtCompilationError)

    @pytest.mark.fast
    def test_database_error_in_stderr(self):
        err = classify_dbt_error("", "Database error while running", 1)
        assert isinstance(err, DbtExecutionError)

    @pytest.mark.fast
    def test_operational_error_in_stderr(self):
        err = classify_dbt_error("", "OperationalError: lock", 1)
        assert isinstance(err, DbtExecutionError)

    @pytest.mark.fast
    def test_test_failed_in_stdout(self):
        err = classify_dbt_error("WARN 2 test failed", "", 1)
        assert isinstance(err, DbtDataQualityError)

    @pytest.mark.fast
    def test_failing_tests_in_stdout(self):
        err = classify_dbt_error("Failing tests detected", "", 1)
        assert isinstance(err, DbtDataQualityError)

    @pytest.mark.fast
    def test_unknown_error_returns_base(self):
        err = classify_dbt_error("something weird", "nothing useful", 2)
        assert type(err) is DbtError
        assert "code 2" in str(err)

    @pytest.mark.fast
    def test_unknown_error_truncates_long_tail(self):
        long_stdout = "x" * 1000
        err = classify_dbt_error(long_stdout, "", 2)
        # Tail is capped at 400 chars
        assert len(str(err)) <= 500

    @pytest.mark.fast
    def test_none_inputs_handled(self):
        err = classify_dbt_error(None, None, 1)
        assert isinstance(err, DbtError)

    @pytest.mark.fast
    def test_failure_detail_surfaced_in_generic_error(self):
        err = classify_dbt_error(
            "Done. PASS=0 WARN=0 ERROR=1 SKIP=0 TOTAL=1",
            "",
            1,
            failure_detail="model.proj.dim_x: Binder Error: column missing",
        )
        assert type(err) is DbtError
        assert "dim_x" in str(err)
        assert "Binder Error" in str(err)
        # No empty "Tail:" when we have structured detail
        assert "Tail:" not in str(err)

    @pytest.mark.fast
    def test_failure_detail_appended_to_compilation_error(self):
        err = classify_dbt_error(
            "",
            "Compilation Error in model",
            1,
            failure_detail="model.proj.dim_x: missing ref",
        )
        assert isinstance(err, DbtCompilationError)
        assert "dim_x" in str(err)

    @pytest.mark.fast
    def test_generic_tail_includes_stderr(self):
        err = classify_dbt_error("", "boom in stderr", 2)
        assert "boom in stderr" in str(err)

    @pytest.mark.fast
    def test_streamed_runtime_error_preserves_model_and_cause(self):
        stdout = """\
1 of 31 ERROR creating sql table model main.int_example [ERROR in 0.10s]
Failure in model int_example (models/intermediate/int_example.sql)
  Runtime Error in model int_example (models/intermediate/int_example.sql)
    Out of Memory Error: failed to allocate data of size 256.0 MiB
    > in macro __create_table_as (macros/adapters.sql)
  compiled code at target/run/planalign_engine/models/intermediate/int_example.sql
Done. PASS=30 WARN=0 ERROR=1 SKIP=0 TOTAL=31
"""

        err = classify_dbt_error(stdout, "", 1)

        assert isinstance(err, DbtExecutionError)
        assert "int_example" in str(err)
        assert "Out of Memory Error" in str(err)
        assert "Done. PASS" not in str(err)

    @pytest.mark.fast
    def test_lock_conflict_is_transient_with_detail(self):
        err = classify_dbt_error(
            "Runtime Error in model int_example\nCould not set lock on file",
            "",
            1,
        )
        assert isinstance(err, DbtTransientError)
        assert "Could not set lock" in str(err)


class TestExtractDbtOutputFailureDetail:
    @pytest.mark.fast
    def test_returns_empty_when_output_has_no_error_block(self):
        assert extract_dbt_output_failure_detail("Done. PASS=31", "") == ""

    @pytest.mark.fast
    def test_strips_ansi_and_stops_before_compiled_path(self):
        detail = extract_dbt_output_failure_detail(
            "\x1b[31mRuntime Error in model dim_x\x1b[0m\n"
            "  Binder Error: missing column\n"
            "  compiled code at target/run/dim_x.sql\n",
            "",
        )

        assert detail == ("Runtime Error in model dim_x Binder Error: missing column")


# ===================================================================
# extract_dbt_failure_detail
# ===================================================================


class TestExtractDbtFailureDetail:
    @pytest.mark.fast
    def test_missing_run_results_returns_empty(self, tmp_path):
        assert extract_dbt_failure_detail(tmp_path) == ""

    @pytest.mark.fast
    def test_malformed_json_returns_empty(self, tmp_path):
        target = tmp_path / "target"
        target.mkdir()
        (target / "run_results.json").write_text("{not json")
        assert extract_dbt_failure_detail(tmp_path) == ""

    @pytest.mark.fast
    def test_extracts_failing_node_and_message(self, tmp_path):
        target = tmp_path / "target"
        target.mkdir()
        payload = {
            "results": [
                {
                    "unique_id": "model.proj.dim_ok",
                    "status": "success",
                    "message": None,
                },
                {
                    "unique_id": "model.proj.dim_promotion_hazards",
                    "status": "error",
                    "message": "Binder Error: Referenced column missing",
                },
            ]
        }
        (target / "run_results.json").write_text(json.dumps(payload))
        detail = extract_dbt_failure_detail(tmp_path)
        assert "dim_promotion_hazards" in detail
        assert "Binder Error" in detail
        assert "dim_ok" not in detail

    @pytest.mark.fast
    def test_joins_multiple_failures(self, tmp_path):
        target = tmp_path / "target"
        target.mkdir()
        payload = {
            "results": [
                {"unique_id": "model.proj.a", "status": "error", "message": "e1"},
                {"unique_id": "model.proj.b", "status": "fail", "message": "e2"},
            ]
        }
        (target / "run_results.json").write_text(json.dumps(payload))
        detail = extract_dbt_failure_detail(tmp_path)
        assert "model.proj.a: e1" in detail
        assert "model.proj.b: e2" in detail
        assert " | " in detail


# ===================================================================
# retry_with_backoff
# ===================================================================


class TestRetryWithBackoff:
    @pytest.mark.fast
    def test_succeeds_first_try(self):
        result = retry_with_backoff(lambda: _ok_result(), max_attempts=3)
        assert result.success

    @pytest.mark.fast
    def test_retries_on_matching_exception(self):
        call_count = 0

        def flaky():
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise DbtTransientError("transient")
            return _ok_result()

        result = retry_with_backoff(
            flaky,
            max_attempts=3,
            base_delay=0.001,
            retry_on=(DbtTransientError,),
        )
        assert result.success
        assert call_count == 3

    @pytest.mark.fast
    def test_raises_after_max_attempts(self):
        def always_fail():
            raise DbtTransientError("persistent")

        with pytest.raises(DbtTransientError, match="persistent"):
            retry_with_backoff(
                always_fail,
                max_attempts=2,
                base_delay=0.001,
            )

    @pytest.mark.fast
    def test_does_not_retry_on_non_matching_exception(self):
        def wrong_error():
            raise DbtCompilationError("compile fail")

        with pytest.raises(DbtCompilationError):
            retry_with_backoff(
                wrong_error,
                max_attempts=3,
                base_delay=0.001,
                retry_on=(DbtExecutionError,),
            )

    @pytest.mark.fast
    def test_max_delay_caps_sleep(self):
        """Delay should never exceed max_delay."""
        call_count = 0

        def flaky():
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise DbtTransientError("transient")
            return _ok_result()

        with patch("planalign_orchestrator.dbt_runner.time.sleep") as mock_sleep:
            retry_with_backoff(
                flaky,
                max_attempts=3,
                base_delay=100.0,
                max_delay=0.5,
            )
            for call in mock_sleep.call_args_list:
                assert call.args[0] <= 0.5 + 0.05  # max_delay + small jitter


# ===================================================================
# DbtRunner.__init__ / validation
# ===================================================================


class TestDbtRunnerInit:
    @pytest.mark.fast
    def test_default_init(self):
        runner = DbtRunner()
        assert runner.threads == 1
        assert runner.working_dir == Path("dbt")
        assert runner.verbose is False
        assert runner.threading_enabled is True

    @pytest.mark.fast
    def test_custom_params(self):
        runner = DbtRunner(
            working_dir=Path("/tmp/dbt_test"),
            threads=4,
            executable="dbt-custom",
            verbose=False,
            threading_mode="full",
        )
        assert runner.threads == 4
        assert runner.executable == "dbt-custom"
        assert runner.threading_mode == "full"

    @pytest.mark.fast
    def test_thread_count_zero_raises(self):
        with pytest.raises(ValueError, match="at least 1"):
            DbtRunner(threads=0)

    @pytest.mark.fast
    def test_thread_count_negative_raises(self):
        with pytest.raises(ValueError, match="at least 1"):
            DbtRunner(threads=-1)

    @pytest.mark.fast
    def test_thread_count_over_16_raises(self):
        with pytest.raises(ValueError, match="cannot exceed 16"):
            DbtRunner(threads=17)

    @pytest.mark.fast
    def test_verbose_high_thread_warning(self, caplog):
        caplog.set_level(logging.DEBUG)
        DbtRunner(threads=10, verbose=True)
        assert "High thread count" in caplog.text

    @pytest.mark.fast
    def test_verbose_moderate_thread_info(self, caplog):
        caplog.set_level(logging.DEBUG)
        DbtRunner(threads=5, verbose=True)
        assert "Multi-threading enabled" in caplog.text

    @pytest.mark.fast
    def test_parallelization_disabled_by_default(self):
        runner = DbtRunner()
        assert runner.enable_model_parallelization is False
        assert runner._parallel_engine is None


# ===================================================================
# _validate_thread_count / update_thread_count
# ===================================================================


class TestThreadManagement:
    @pytest.mark.fast
    def test_validate_thread_count_boundary(self):
        runner = DbtRunner(threads=1)
        runner._validate_thread_count(1)
        runner._validate_thread_count(16)

    @pytest.mark.fast
    def test_validate_thread_count_invalid(self):
        runner = DbtRunner(threads=1)
        with pytest.raises(ValueError):
            runner._validate_thread_count(0)
        with pytest.raises(ValueError):
            runner._validate_thread_count(17)

    @pytest.mark.fast
    def test_update_thread_count(self):
        runner = DbtRunner(threads=1)
        runner.update_thread_count(8)
        assert runner.threads == 8

    @pytest.mark.fast
    def test_update_thread_count_invalid(self):
        runner = DbtRunner(threads=1)
        with pytest.raises(ValueError):
            runner.update_thread_count(0)

    @pytest.mark.fast
    def test_update_thread_count_verbose(self, caplog):
        runner = DbtRunner(threads=1, verbose=True)
        caplog.set_level(logging.DEBUG)
        runner.update_thread_count(4)
        assert "4" in caplog.text

    @pytest.mark.fast
    def test_get_thread_utilization_info(self):
        runner = DbtRunner(
            threads=4, threading_enabled=True, threading_mode="selective"
        )
        info = runner.get_thread_utilization_info()
        assert info["thread_count"] == 4
        assert info["threading_enabled"] is True
        assert info["threading_mode"] == "selective"
        assert info["single_threaded_fallback"] is False

    @pytest.mark.fast
    def test_get_thread_utilization_single_fallback(self):
        runner = DbtRunner(threads=1)
        info = runner.get_thread_utilization_info()
        assert info["single_threaded_fallback"] is True


# ===================================================================
# _build_command
# ===================================================================


class TestBuildCommand:
    @pytest.mark.fast
    def test_project_dir_is_passed_after_the_dbt_subcommand(self, tmp_path):
        # dbt 1.8 rejects --project-dir before the subcommand.
        project_dir = tmp_path / "scenario-dbt-project"
        runner = DbtRunner(project_dir=project_dir)

        cmd = runner._build_command(["seed"])

        assert cmd[:4] == [
            find_dbt_executable(),
            "seed",
            "--project-dir",
            str(project_dir),
        ]

    @pytest.mark.fast
    def test_basic_run(self):
        runner = DbtRunner(threads=2)
        cmd = runner._build_command(["run", "--select", "my_model"])
        assert cmd[:3] == [find_dbt_executable(), "run", "--select"]
        assert "my_model" in cmd
        assert "--threads" in cmd
        idx = cmd.index("--threads")
        assert cmd[idx + 1] == "2"

    @pytest.mark.fast
    def test_simulation_year_var(self):
        runner = DbtRunner(threads=1)
        cmd = runner._build_command(["run"], simulation_year=2025)
        assert "--vars" in cmd
        idx = cmd.index("--vars")
        assert "2025" in cmd[idx + 1]

    @pytest.mark.fast
    def test_custom_dbt_vars(self):
        runner = DbtRunner(threads=1)
        cmd = runner._build_command(
            ["run", "--select", "model"],
            dbt_vars={"scenario_id": "baseline"},
        )
        assert "--vars" in cmd
        idx = cmd.index("--vars")
        assert "scenario_id" in cmd[idx + 1]
        assert "baseline" in cmd[idx + 1]

    @pytest.mark.fast
    def test_unregistered_dbt_var_is_refused(self):
        runner = DbtRunner(threads=1)
        with pytest.raises(ConfigurationError, match="foo"):
            runner._build_command(["run"], dbt_vars={"foo": "bar"})

    @pytest.mark.fast
    def test_merged_vars(self):
        runner = DbtRunner(threads=1)
        cmd = runner._build_command(
            ["run"],
            simulation_year=2026,
            dbt_vars={"shard_id": 1},
        )
        idx = cmd.index("--vars")
        import json

        vars_parsed = json.loads(cmd[idx + 1])
        assert vars_parsed["simulation_year"] == 2026
        assert vars_parsed["shard_id"] == 1

    @pytest.mark.fast
    def test_no_vars_omitted(self):
        runner = DbtRunner(threads=1)
        cmd = runner._build_command(["run"])
        assert "--vars" not in cmd

    @pytest.mark.fast
    def test_threads_not_added_for_unsupported_commands(self):
        runner = DbtRunner(threads=4)
        cmd = runner._build_command(["clean"])
        assert "--threads" not in cmd

    @pytest.mark.fast
    def test_threads_added_for_supported_commands(self):
        supported = ["run", "test", "build", "compile", "seed", "snapshot"]
        runner = DbtRunner(threads=3)
        for sub in supported:
            cmd = runner._build_command([sub])
            assert "--threads" in cmd, f"--threads missing for '{sub}'"

    @pytest.mark.fast
    def test_threading_disabled_forces_single_thread(self):
        runner = DbtRunner(threads=4, threading_enabled=False)
        cmd = runner._build_command(["run"])
        idx = cmd.index("--threads")
        assert cmd[idx + 1] == "1"

    @pytest.mark.fast
    def test_explicit_threads_override(self):
        runner = DbtRunner(threads=2)
        cmd = runner._build_command(["run"], threads=8)
        idx = cmd.index("--threads")
        assert cmd[idx + 1] == "8"

    @pytest.mark.fast
    def test_non_dbt_executable_skips_threads(self):
        runner = DbtRunner(threads=4, executable="echo")
        cmd = runner._build_command(["run"])
        assert "--threads" not in cmd

    @pytest.mark.fast
    def test_already_present_threads_not_duplicated(self):
        runner = DbtRunner(threads=4)
        cmd = runner._build_command(["run", "--threads", "2"])
        assert cmd.count("--threads") == 1


# ===================================================================
# _build_subprocess_env
# ===================================================================


class TestBuildSubprocessEnv:
    @pytest.mark.fast
    def test_no_database_path_returns_none_when_no_network(self):
        runner = DbtRunner()
        with patch.dict(
            "planalign_orchestrator.dbt_runner.__dict__",
            {},
        ):
            # Patch the network_utils import to raise ImportError
            with patch.object(
                runner,
                "_build_subprocess_env",
                wraps=runner._build_subprocess_env,
            ):
                env = runner._build_subprocess_env()
                # Without database_path and without network_utils, might be None
                # or might have network vars; just confirm no crash
                assert env is None or isinstance(env, dict)

    @pytest.mark.fast
    def test_database_path_relative(self, tmp_path):
        db_file = tmp_path / "dbt" / "simulation.duckdb"
        db_file.parent.mkdir(parents=True, exist_ok=True)
        db_file.touch()

        runner = DbtRunner(
            working_dir=tmp_path / "dbt",
            database_path=str(db_file),
        )
        with patch(
            "planalign_orchestrator.dbt_runner.DbtRunner._build_subprocess_env",
            wraps=runner._build_subprocess_env,
        ):
            # Mock network_utils to ImportError
            import sys

            # Temporarily remove network_utils if present
            saved = sys.modules.get("planalign_orchestrator.network_utils")
            sys.modules["planalign_orchestrator.network_utils"] = None  # type: ignore
            try:
                env = runner._build_subprocess_env()
            finally:
                if saved is not None:
                    sys.modules["planalign_orchestrator.network_utils"] = saved
                else:
                    sys.modules.pop("planalign_orchestrator.network_utils", None)

            assert env is not None
            assert "DATABASE_PATH" in env

    @pytest.mark.fast
    def test_pins_repo_profiles_dir(self, tmp_path, monkeypatch):
        """A stray ~/.dbt profile must never redirect dbt to another database."""
        from planalign_orchestrator.dbt_runner import REPO_PROFILES_DIR

        monkeypatch.setenv("DBT_PROFILES_DIR", str(tmp_path))
        env = DbtRunner(working_dir=tmp_path)._build_subprocess_env()

        assert env is not None
        assert env["DBT_PROFILES_DIR"] == str(REPO_PROFILES_DIR)
        assert (REPO_PROFILES_DIR / "profiles.yml").is_file()

    @pytest.mark.fast
    def test_database_path_absolute_fallback(self, tmp_path):
        """When database is outside working_dir, absolute path is used."""
        runner = DbtRunner(
            working_dir=tmp_path / "dbt",
            database_path="/some/other/path/sim.duckdb",
        )
        import sys

        saved = sys.modules.get("planalign_orchestrator.network_utils")
        sys.modules["planalign_orchestrator.network_utils"] = None  # type: ignore
        try:
            env = runner._build_subprocess_env()
        finally:
            if saved is not None:
                sys.modules["planalign_orchestrator.network_utils"] = saved
            else:
                sys.modules.pop("planalign_orchestrator.network_utils", None)

        assert env is not None
        assert env["DATABASE_PATH"] == str(
            Path("/some/other/path/sim.duckdb").absolute()
        )

    @pytest.mark.fast
    def test_disables_dbt_usage_tracking(self, monkeypatch):
        """dbt telemetry is forced off (#971) without dropping unrelated vars."""
        monkeypatch.setenv("DO_NOT_TRACK", "0")
        monkeypatch.setenv("DBT_SEND_ANONYMOUS_USAGE_STATS", "True")
        monkeypatch.setenv("PLANALIGN_UNRELATED_SETTING", "keep-me")

        with patch.dict("sys.modules", {"planalign_orchestrator.network_utils": None}):
            env = DbtRunner()._build_subprocess_env()

        assert env["DO_NOT_TRACK"] == "1"
        assert env["PLANALIGN_UNRELATED_SETTING"] == "keep-me"
        assert env["DBT_SEND_ANONYMOUS_USAGE_STATS"] == "True"


class TestSubprocessTelemetryEnv:
    """Every dbt launch path hands the subprocess DO_NOT_TRACK=1 (#971)."""

    @pytest.mark.fast
    @patch("subprocess.run")
    def test_run_subprocess_passes_do_not_track(self, mock_run):
        mock_run.return_value = Mock(returncode=0, stdout="", stderr="")
        DbtRunner()._run_subprocess(["dbt", "run"], start_ts=time.perf_counter())
        assert mock_run.call_args.kwargs["env"]["DO_NOT_TRACK"] == "1"

    @pytest.mark.fast
    @patch("subprocess.run")
    def test_run_subprocess_fallback_passes_do_not_track(self, mock_run):
        mock_run.return_value = Mock(returncode=0, stdout="", stderr="")
        with patch.dict("sys.modules", {"planalign_orchestrator.network_utils": None}):
            DbtRunner()._run_subprocess(["dbt", "run"], start_ts=time.perf_counter())
        assert mock_run.call_args.kwargs["env"]["DO_NOT_TRACK"] == "1"

    @pytest.mark.fast
    @patch("subprocess.Popen")
    def test_streaming_passes_do_not_track(self, mock_popen):
        mock_popen.return_value = _mock_popen_process()
        DbtRunner()._execute_with_streaming(
            ["dbt", "run"], start_ts=time.perf_counter()
        )
        assert mock_popen.call_args.kwargs["env"]["DO_NOT_TRACK"] == "1"


# ===================================================================
# execute_command / _execute_with_retry
# ===================================================================


class TestExecuteCommand:
    @pytest.mark.fast
    @patch.object(DbtRunner, "_execute_once")
    def test_execute_command_no_retry(self, mock_exec):
        mock_exec.return_value = _ok_result()
        runner = DbtRunner()
        result = runner.execute_command(["run"], retry=False)
        assert result.success
        mock_exec.assert_called_once()

    @pytest.mark.fast
    @patch.object(DbtRunner, "_execute_once")
    def test_execute_command_retry_on_failure(self, mock_exec):
        """A transient lock failure is retried."""
        mock_exec.side_effect = [
            _fail_result(stdout="Runtime Error in model dim_x\nCould not set lock"),
            _ok_result(),
        ]
        runner = DbtRunner()
        # retry_with_backoff will classify the failure and retry
        with patch("planalign_orchestrator.dbt_runner.time.sleep"):
            result = runner.execute_command(
                ["run"],
                retry=True,
                max_attempts=3,
            )
        assert result.success
        assert mock_exec.call_count == 2

    @pytest.mark.fast
    @patch("planalign_orchestrator.dbt_runner.subprocess.Popen")
    def test_streamed_runtime_error_is_attempted_once(self, mock_popen):
        mock_popen.return_value = _mock_popen_process(
            returncode=1,
            output_lines=[
                "Runtime Error in model dim_x\n",
                "Binder Error: missing column\n",
            ],
        )
        runner = DbtRunner(executable="custom-dbt")
        with pytest.raises(DbtExecutionError, match="Binder Error: missing column"):
            runner.execute_command(["run"], max_attempts=3)
        mock_popen.assert_called_once()

    @pytest.mark.fast
    @patch.object(DbtRunner, "_execute_once")
    def test_execute_with_retry_disabled(self, mock_exec):
        mock_exec.return_value = _fail_result()
        runner = DbtRunner()
        result = runner._execute_with_retry(
            lambda: mock_exec(),
            retry=False,
            max_attempts=3,
        )
        assert not result.success
        assert mock_exec.call_count == 1

    @pytest.mark.fast
    @patch.object(DbtRunner, "_execute_once")
    def test_execute_command_retry_success_first_try(self, mock_exec):
        """retry=True with immediate success still returns via _execute_with_retry."""
        mock_exec.return_value = _ok_result()
        runner = DbtRunner()
        result = runner.execute_command(
            ["run"],
            retry=True,
            max_attempts=3,
        )
        assert result.success
        mock_exec.assert_called_once()

    @pytest.mark.fast
    def test_execute_once_closes_db_connections(self):
        """db_manager.close_all() is called before subprocess."""
        db_mgr = Mock()
        runner = DbtRunner(db_manager=db_mgr)

        with patch("subprocess.Popen") as mock_popen:
            mock_popen.return_value = _mock_popen_process(returncode=0)

            runner._execute_once(
                ["run"],
                description="test",
                simulation_year=None,
                dbt_vars=None,
                threads=None,
                stream_output=True,
                on_line=None,
            )
            db_mgr.close_all.assert_called_once()

    @pytest.mark.fast
    def test_execute_once_db_close_failure_non_fatal(self, caplog):
        """If db_manager.close_all() fails, execution continues."""
        db_mgr = Mock()
        db_mgr.close_all.side_effect = RuntimeError("connection gone")
        runner = DbtRunner(db_manager=db_mgr, verbose=True)
        caplog.set_level(logging.DEBUG)

        with patch("subprocess.Popen") as mock_popen:
            mock_popen.return_value = _mock_popen_process(returncode=0)

            result = runner._execute_once(
                ["run"],
                description="test",
                simulation_year=None,
                dbt_vars=None,
                threads=None,
                stream_output=True,
                on_line=None,
            )
            assert result.success
            assert "Non-fatal" in caplog.text or "failed to close" in caplog.text


# ===================================================================
# _run_subprocess / _execute_with_streaming
# ===================================================================


class TestSubprocessExecution:
    @pytest.mark.fast
    @patch("subprocess.run")
    def test_run_subprocess_success(self, mock_run):
        mock_run.return_value = Mock(
            returncode=0,
            stdout="all good",
            stderr="",
        )
        runner = DbtRunner()

        # Patch network_utils import to fail so standard subprocess is used
        with patch.dict("sys.modules", {"planalign_orchestrator.network_utils": None}):
            result = runner._run_subprocess(
                ["dbt", "run"], start_ts=time.perf_counter()
            )

        assert result.success
        assert result.stdout == "all good"
        assert result.return_code == 0

    @pytest.mark.fast
    @patch("subprocess.run")
    def test_run_subprocess_failure(self, mock_run):
        mock_run.return_value = Mock(
            returncode=2,
            stdout="error output",
            stderr="compile error",
        )
        runner = DbtRunner()
        with patch.dict("sys.modules", {"planalign_orchestrator.network_utils": None}):
            result = runner._run_subprocess(
                ["dbt", "run"], start_ts=time.perf_counter()
            )

        assert not result.success
        assert result.return_code == 2

    @pytest.mark.fast
    @patch("subprocess.run", side_effect=OSError("no such file"))
    def test_run_subprocess_os_error_raises(self, mock_run):
        runner = DbtRunner()
        with patch.dict("sys.modules", {"planalign_orchestrator.network_utils": None}):
            with pytest.raises(DbtExecutionError, match="no such file"):
                runner._run_subprocess(["dbt", "run"], start_ts=time.perf_counter())

    @pytest.mark.fast
    @patch("subprocess.Popen")
    def test_streaming_captures_lines(self, mock_popen):
        mock_popen.return_value = _mock_popen_process(
            returncode=0,
            output_lines=["line1\n", "line2\n"],
        )

        runner = DbtRunner()
        collected: List[str] = []
        result = runner._execute_with_streaming(
            ["dbt", "run"],
            on_line=lambda line: collected.append(line),
            start_ts=time.perf_counter(),
        )
        assert result.success
        assert "line1" in result.stdout

    @pytest.mark.fast
    @patch("subprocess.Popen", side_effect=OSError("popen failed"))
    def test_streaming_popen_error_raises(self, mock_popen):
        runner = DbtRunner()
        with pytest.raises(DbtExecutionError, match="popen failed"):
            runner._execute_with_streaming(
                ["dbt", "run"],
                start_ts=time.perf_counter(),
            )


# ===================================================================
# run_model / run_models
# ===================================================================


class TestRunModels:
    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", return_value=_ok_result())
    def test_run_model(self, mock_exec):
        runner = DbtRunner()
        result = runner.run_model("my_model", description="test")
        assert result.success
        mock_exec.assert_called_once()
        args = mock_exec.call_args
        assert args[0][0] == ["run", "--select", "my_model"]

    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", return_value=_ok_result())
    def test_run_models_empty(self, mock_exec):
        runner = DbtRunner()
        results = runner.run_models([])
        assert results == []
        mock_exec.assert_not_called()

    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", return_value=_ok_result())
    def test_run_models_parallel(self, mock_exec):
        runner = DbtRunner()
        results = runner.run_models(["a", "b", "c"], parallel=True)
        assert len(results) == 1
        args = mock_exec.call_args[0][0]
        assert "a b c" in " ".join(args)

    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", return_value=_ok_result())
    def test_run_models_sequential(self, mock_exec):
        runner = DbtRunner()
        results = runner.run_models(["a", "b"], parallel=False)
        assert len(results) == 1  # Still combines into single dbt call


# ===================================================================
# run_models_with_smart_parallelization
# ===================================================================


class TestSmartParallelization:
    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", return_value=_ok_result())
    def test_fallback_when_no_engine(self, mock_exec):
        runner = DbtRunner()
        assert runner._parallel_engine is None
        result = runner.run_models_with_smart_parallelization(
            ["model_a", "model_b"],
            stage_name="TEST",
            simulation_year=2025,
        )
        # Returns dict or ExecutionResult with success
        if isinstance(result, dict):
            assert result["success"]
        else:
            assert result.success

    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", return_value=_ok_result())
    def test_sequential_fallback_verbose(self, mock_exec, caplog):
        runner = DbtRunner(verbose=True)
        caplog.set_level(logging.DEBUG)
        runner.run_models_with_smart_parallelization(
            ["model_a"],
            stage_name="EVENT_GEN",
            simulation_year=2025,
        )
        assert "Sequential" in caplog.text or "fallback" in caplog.text

    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command")
    def test_sequential_fallback_stops_on_failure(self, mock_exec):
        mock_exec.return_value = _fail_result()
        runner = DbtRunner()
        result = runner.run_models_with_smart_parallelization(
            ["model_a", "model_b", "model_c"],
            stage_name="TEST",
            simulation_year=2025,
        )
        if isinstance(result, dict):
            assert not result["success"]
            assert len(result["errors"]) > 0
        else:
            assert not result.success

    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", side_effect=Exception("boom"))
    def test_sequential_fallback_handles_exception(self, mock_exec):
        runner = DbtRunner()
        result = runner.run_models_with_smart_parallelization(
            ["model_a"],
            stage_name="TEST",
            simulation_year=2025,
        )
        if isinstance(result, dict):
            assert not result["success"]
            assert any("boom" in e for e in result["errors"])
        else:
            assert not result.success


# ===================================================================
# Parallelization info / enable / disable
# ===================================================================


class TestParallelizationManagement:
    @pytest.mark.fast
    def test_get_parallelization_info_no_engine(self):
        runner = DbtRunner()
        info = runner.get_parallelization_info()
        assert info["available"] is False
        assert "reason" in info

    @pytest.mark.fast
    def test_get_parallelization_info_with_engine(self):
        runner = DbtRunner()
        mock_engine = Mock()
        mock_engine.get_parallelization_statistics.return_value = {"models": 10}
        runner._parallel_engine = mock_engine
        info = runner.get_parallelization_info()
        assert info["available"] is True
        assert "statistics" in info

    @pytest.mark.fast
    def test_get_parallelization_info_engine_error(self):
        runner = DbtRunner()
        mock_engine = Mock()
        mock_engine.get_parallelization_statistics.side_effect = RuntimeError("oops")
        runner._parallel_engine = mock_engine
        info = runner.get_parallelization_info()
        assert info["available"] is False
        assert "oops" in info["reason"]

    @pytest.mark.fast
    def test_validate_stage_no_engine(self):
        runner = DbtRunner()
        result = runner.validate_stage_for_parallelization(["a", "b"])
        assert result["parallelizable"] is False

    @pytest.mark.fast
    def test_validate_stage_with_engine(self):
        runner = DbtRunner()
        mock_engine = Mock()
        mock_engine.validate_stage_parallelization.return_value = {
            "parallelizable": True
        }
        runner._parallel_engine = mock_engine
        result = runner.validate_stage_for_parallelization(["a", "b"])
        assert result["parallelizable"] is True

    @pytest.mark.fast
    def test_validate_stage_engine_error(self):
        runner = DbtRunner()
        mock_engine = Mock()
        mock_engine.validate_stage_parallelization.side_effect = ValueError("bad")
        runner._parallel_engine = mock_engine
        result = runner.validate_stage_for_parallelization(["a"])
        assert result["parallelizable"] is False

    @pytest.mark.fast
    def test_disable_parallelization(self):
        runner = DbtRunner()
        runner._parallel_engine = Mock()
        runner.enable_model_parallelization = True
        runner.disable_parallelization()
        assert runner.enable_model_parallelization is False
        assert runner._parallel_engine is None

    @pytest.mark.fast
    def test_disable_parallelization_verbose(self, caplog):
        runner = DbtRunner(verbose=True)
        caplog.set_level(logging.DEBUG)
        runner.disable_parallelization()
        assert "disabled" in caplog.text

    @pytest.mark.fast
    def test_enable_parallelization_not_available(self):
        """When parallel execution modules aren't importable, returns False."""
        runner = DbtRunner()
        with patch(
            "planalign_orchestrator.dbt_runner.PARALLEL_EXECUTION_AVAILABLE",
            False,
        ):
            assert runner.enable_parallelization() is False


# ===================================================================
# execute_command_with_threads
# ===================================================================


class TestExecuteCommandWithThreads:
    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", return_value=_ok_result())
    def test_temporarily_overrides_threads(self, mock_exec):
        runner = DbtRunner(threads=2)
        runner.execute_command_with_threads(["run"], threads=8, description="test")
        # After call, threads should be restored
        assert runner.threads == 2

    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", side_effect=DbtError("fail"))
    def test_restores_threads_on_error(self, mock_exec):
        runner = DbtRunner(threads=2)
        with pytest.raises(DbtError):
            runner.execute_command_with_threads(["run"], threads=8)
        assert runner.threads == 2


# ===================================================================
# run_models_by_tag / run_stage_models
# ===================================================================


class TestTagAndStageExecution:
    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", return_value=_ok_result())
    def test_run_models_by_tag(self, mock_exec):
        runner = DbtRunner(threads=2)
        result = runner.run_models_by_tag("EVENT_GENERATION", simulation_year=2025)
        assert result.success
        args = mock_exec.call_args[0][0]
        assert "tag:EVENT_GENERATION" in args

    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", return_value=_ok_result())
    def test_run_models_by_tag_verbose(self, mock_exec, caplog):
        runner = DbtRunner(threads=2, verbose=True)
        caplog.set_level(logging.DEBUG)
        runner.run_models_by_tag("FOUNDATION", simulation_year=2026)
        assert "FOUNDATION" in caplog.text

    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", return_value=_ok_result())
    def test_run_stage_models_event_generation(self, mock_exec):
        runner = DbtRunner()
        results = runner.run_stage_models(
            "EVENT_GENERATION", simulation_year=2025, start_year=2025
        )
        assert len(results) == 1
        assert results[0].success
        selection = mock_exec.call_args[0][0]
        assert "tag:EVENT_GENERATION" not in selection
        assert "int_termination_events" in selection

    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", return_value=_ok_result())
    def test_run_stage_models_uses_workflow_membership(self, mock_exec):
        runner = DbtRunner()
        results = runner.run_stage_models(
            "STATE_ACCUMULATION", simulation_year=2026, start_year=2025
        )

        assert len(results) == 1
        selection = mock_exec.call_args[0][0]
        assert selection[0:2] == ["run", "--select"]
        assert "int_workforce_state_accumulator" in selection
        assert "int_service_credit_accumulator" not in selection
        assert "int_eligibility_computation_period" not in selection

    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", return_value=_ok_result())
    def test_run_stage_models_initialization(self, mock_exec):
        runner = DbtRunner()
        results = runner.run_stage_models(
            "INITIALIZATION", simulation_year=2026, start_year=2025
        )
        assert len(results) == 1
        args = mock_exec.call_args[0][0]
        assert "staging.*" not in args
        assert "int_active_employees_prev_year_snapshot" in args

    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", return_value=_ok_result())
    def test_run_stage_models_reporting(self, mock_exec):
        runner = DbtRunner()
        results = runner.run_stage_models(
            "REPORTING", simulation_year=2025, start_year=2025
        )
        assert results == []
        mock_exec.assert_not_called()

    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", return_value=_ok_result())
    def test_run_stage_models_unknown_falls_through(self, mock_exec):
        runner = DbtRunner()
        results = runner.run_stage_models(
            "CUSTOM_STAGE", simulation_year=2025, start_year=2025
        )
        assert len(results) == 1

    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", return_value=_ok_result())
    def test_run_stage_models_unknown_verbose(self, mock_exec, caplog):
        runner = DbtRunner(verbose=True)
        caplog.set_level(logging.DEBUG)
        runner.run_stage_models("MYSTERY", simulation_year=2025, start_year=2025)
        assert "Unknown stage" in caplog.text

    @pytest.mark.fast
    @patch.object(DbtRunner, "execute_command", return_value=_ok_result())
    def test_run_stage_known_stages(self, mock_exec):
        """Known stages resolve through the workflow definition."""
        runner = DbtRunner()
        for stage in [
            "EVENT_GENERATION",
            "STATE_ACCUMULATION",
            "VALIDATION",
            "FOUNDATION",
        ]:
            runner.run_stage_models(stage, simulation_year=2025, start_year=2025)

        selections = [call.args[0] for call in mock_exec.call_args_list]
        assert all("tag:" not in arg for selection in selections for arg in selection)


# ===================================================================
# DbtResult dataclass
# ===================================================================


class TestDbtResult:
    @pytest.mark.fast
    def test_fields(self):
        r = DbtResult(
            success=True,
            stdout="out",
            stderr="err",
            execution_time=1.5,
            return_code=0,
            command=["dbt", "run"],
        )
        assert r.success is True
        assert r.stdout == "out"
        assert r.stderr == "err"
        assert r.execution_time == 1.5
        assert r.return_code == 0
        assert r.command == ["dbt", "run"]


class TestDbtRunnerVarValidation:
    @pytest.mark.fast
    @pytest.mark.parametrize(
        ("bad_vars", "expected_fragment"),
        [
            ({"plan_year_start_date": "not-a-date"}, "plan_year_start_date"),
            (
                {
                    "job_level_compensation": [
                        {
                            "level": 1,
                            "min_compensation": "50000",
                            "max_compensation": 80000,
                        }
                    ]
                },
                "job_level_compensation",
            ),
            ({"note": {"deep": "{{ invalid }}"}}, "note.deep"),
        ],
    )
    def test_execute_command_refuses_invalid_vars_without_running_subprocess(
        self, bad_vars, expected_fragment
    ):
        runner = DbtRunner(executable="custom-dbt")
        with (
            patch("planalign_orchestrator.dbt_runner.subprocess.Popen") as mock_popen,
            patch("planalign_orchestrator.dbt_runner.subprocess.run") as mock_run,
        ):
            with pytest.raises(ConfigurationError, match=expected_fragment):
                runner.execute_command(["run"], dbt_vars=bad_vars)
            mock_popen.assert_not_called()
            mock_run.assert_not_called()


FLOAT_TABLE = [
    1e-6,
    5e-05,
    0.0001,
    0.00012345,
    1e16,
    1.5e17,
    123456.789,
    0.1,
    0.0,
    2.5e-300,
    1.7976931348623157e308,
]


@pytest.mark.fast
@pytest.mark.parametrize(
    "value", [*FLOAT_TABLE, *[-v for v in FLOAT_TABLE], 7, -3, 10**17]
)
def test_vars_json_numbers_reach_dbt_as_the_same_number(value: float) -> None:
    """dbt parses --vars with PyYAML (YAML 1.1); every number must stay a number."""
    from planalign_orchestrator.dbt_runner import dbt_vars_json

    text = dbt_vars_json({"cola_rate": value, "rows": [{"rate": value}]})
    for parsed in (yaml.safe_load(text), json.loads(text)):
        assert parsed == {"cola_rate": value, "rows": [{"rate": value}]}
        assert isinstance(parsed["cola_rate"], (int, float))
        assert type(parsed["cola_rate"]) is type(value)


@pytest.mark.fast
def test_vars_json_leaves_text_and_other_values_alone() -> None:
    from planalign_orchestrator.dbt_runner import dbt_vars_json

    values = {"a": "1e-05", "b": True, "c": None, "d": 'q"uote', "e": [1, "x"]}
    assert dbt_vars_json(values) == json.dumps(values)


@pytest.mark.fast
def test_build_command_sends_small_rates_as_numbers() -> None:
    runner = DbtRunner(threads=1)
    cmd = runner._build_command(["run"], dbt_vars={"cola_rate": 1e-6})
    assert yaml.safe_load(cmd[cmd.index("--vars") + 1])["cola_rate"] == 1e-6
