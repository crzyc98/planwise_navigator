"""Studio parameter fit & backtest service (#588): the one entry point routers use."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Sequence
from uuid import uuid4

import yaml

from planalign_fit.pack import PackError

from ...models.param_fit import (
    TERMINAL_STATUSES,
    ApplyPreview,
    ApplyRequest,
    FitOptionsModel,
    HistorySet,
    JobError,
    JobInputs,
    ParamFitJob,
    ParamFitJobSummary,
    ParamFitRequest,
    SplitPreview,
    ThresholdsModel,
)
from ...models.scenario import Scenario, ScenarioCreate
from ...models.studio_config import validate_studio_config
from ...storage.workspace_storage import WorkspaceStorage
from ..provenance.capture import config_fingerprint
from ..seed_config_validator import (
    describe_seed_errors,
    seed_errors_for_client,
    validate_seed_configs,
)
from ..scenario_pack import ScenarioPackError, apply_scenario_pack
from ..simulation.run_execution import write_seeds
from ..simulation.run_slots import queue_capacity_exceeded
from . import apply as pack_apply
from .history import HistoryError, HistoryStore, UploadedFile, safe_upload_names
from .jobs import JobStore
from .results import (
    load_result,
    pack_summary,
    report_path,
    safe_read_pack_state,
)
from .runner import (
    CommandFactory,
    JobPaths,
    JobRunner,
    ProcessRegistry,
    build_cli_command,
    default_registry,
    terminate_orphan,
)

logger = logging.getLogger(__name__)
CANCEL_WAIT_SECONDS = 8.0
PACK_UNREADABLE = (
    "This job's parameter pack is missing or unreadable, so its results cannot "
    "be shown or applied. Run the job again to get a new pack."
)

# Services are built per request; the check-then-launch of the one-backtest-
# per-workspace rule must still be atomic across them.
_launch_lock = threading.Lock()


class ParamFitError(Exception):
    """A request the service refuses; ``status`` is the HTTP equivalent."""

    def __init__(self, status: int, detail: str, **extra: Any):
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.extra = extra


def _check_fit_config(merged: dict[str, Any]) -> None:
    """Refuse a config the full Studio model or the seed validator rejects."""
    try:
        validate_studio_config(merged)
    except ValueError as exc:
        raise ParamFitError(422, str(exc)) from exc
    _check_seed_settings(merged)


def _check_seed_settings(config: dict[str, Any]) -> None:
    """Refuse band or promotion hazard settings, naming each field."""
    seed_errors = validate_seed_configs(config)
    if seed_errors:
        raise ParamFitError(
            422,
            f"Invalid seed configuration: {describe_seed_errors(seed_errors)}",
            errors=seed_errors_for_client(seed_errors),
        )


class ParamFitService:
    def __init__(
        self,
        storage: WorkspaceStorage,
        *,
        max_jobs_per_workspace: int = 20,
        max_concurrent_fits: int = 2,
        registry: ProcessRegistry = default_registry,
        command_factory: CommandFactory = build_cli_command,
    ):
        self.storage = storage
        root = storage.workspaces_root
        self.history = HistoryStore(root)
        self.jobs = JobStore(root)
        self.registry = registry
        self.max_jobs = max_jobs_per_workspace
        self.max_concurrent_fits = max_concurrent_fits
        self.runner = JobRunner(
            self.jobs, registry, command_factory, on_finished=self._prune
        )

    # -- history -------------------------------------------------------------

    def create_history(
        self, workspace_id: str, files: Sequence[UploadedFile]
    ) -> HistorySet:
        self._require_workspace(workspace_id)
        try:
            return self.history.create(workspace_id, files)
        except HistoryError as exc:
            raise ParamFitError(422, str(exc)) from exc

    def check_history_upload(self, workspace_id: str, filenames: list[str]) -> Path:
        """Refuse an upload by workspace, file count and type before reading it.

        Returns the folder to stream the upload's files into.
        """
        self._require_workspace(workspace_id)
        try:
            safe_upload_names(filenames)
        except HistoryError as exc:
            raise ParamFitError(422, str(exc)) from exc
        return self.history.upload_dir(workspace_id)

    def list_history(self, workspace_id: str) -> list[HistorySet]:
        self._require_workspace(workspace_id)
        return self.history.list_sets(workspace_id)

    def get_history(self, workspace_id: str, history_id: str) -> HistorySet:
        self._require_workspace(workspace_id)
        try:
            history = self.history.get(workspace_id, history_id)
        except HistoryError as exc:
            raise ParamFitError(422, str(exc)) from exc
        if history is None:
            raise ParamFitError(404, "history set not found")
        return history

    def delete_history(self, workspace_id: str, history_id: str) -> None:
        self._require_workspace(workspace_id)
        in_use = any(
            job.inputs.history_id == history_id
            for job in self._jobs(workspace_id)
            if job.status not in TERMINAL_STATUSES
        )
        if in_use:
            raise ParamFitError(409, "a queued or running job uses this history set")
        if not self.history.delete(workspace_id, history_id):
            raise ParamFitError(404, "history set not found")

    # -- jobs ----------------------------------------------------------------

    def start(self, workspace_id: str, request: ParamFitRequest) -> ParamFitJob:
        self._require_workspace(workspace_id)
        history = self.get_history(workspace_id, request.history_id)
        scenario = self._require_scenario(workspace_id, request.base_scenario_id)
        split = self._split_for(history, request)
        merged = self.storage.get_merged_config(workspace_id, scenario.id) or {}
        job = self._new_job(workspace_id, request, history, scenario, merged, split)
        with _launch_lock:
            if request.mode == "backtest" and self._has_active_backtest(workspace_id):
                raise ParamFitError(
                    409,
                    "A backtest is already running in this workspace. Wait for it "
                    "to finish or cancel it before starting another.",
                )
            # Claimed before the record exists, so a concurrent read can never
            # mistake the new job for one interrupted by a restart.
            self._claim(job)
            try:
                paths = self._prepare_inputs(job, merged, scenario)
                self.jobs.save(job)
            except BaseException:
                self.registry.release(job.job_id)
                self.jobs.remove_job(workspace_id, job.job_id)
                raise
        self.runner.start(job, paths)
        return job

    def get(self, workspace_id: str, job_id: str) -> ParamFitJob:
        self._require_workspace(workspace_id)
        job = self._reconciled(workspace_id, job_id)
        if job.status == "completed":
            self._attach_result(job)
        return job

    def _attach_result(self, job: ParamFitJob) -> None:
        """Add a completed job's result, or say why its pack cannot be read."""
        try:
            job.result = self._result(job)
        except PackError as exc:
            logger.warning("Param-fit job %s pack is unreadable: %s", job.job_id, exc)
            job.result = None
            job.error = JobError(kind="unexpected", message=PACK_UNREADABLE, status=409)

    def list_jobs(self, workspace_id: str) -> list[ParamFitJobSummary]:
        self._require_workspace(workspace_id)
        return [self._summary(job) for job in self._jobs(workspace_id)]

    def cancel(self, workspace_id: str, job_id: str) -> ParamFitJob:
        self._require_workspace(workspace_id)
        job = self._reconciled(workspace_id, job_id)
        if job.status in TERMINAL_STATUSES:
            raise ParamFitError(409, f"job is already {job.status}")
        done = self.registry.cancel(job_id)
        if done is not None:
            done.wait(CANCEL_WAIT_SECONDS)
        return self._reconciled(workspace_id, job_id)

    def report(self, workspace_id: str, job_id: str, kind: str) -> str:
        job = self.get(workspace_id, job_id)
        # get() only returns a record stored under this job's own folder.
        pack_dir = self.jobs.checked_pack_dir(workspace_id, job_id)
        path = (
            report_path(pack_dir, kind)
            if pack_dir is not None and job.status == "completed"
            else None
        )
        if path is None:
            raise ParamFitError(404, f"no {kind} report for this job")
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning(
                "Param-fit job %s %s report is unreadable: %s", job_id, kind, exc
            )
            raise ParamFitError(
                409, f"this job's {kind} report cannot be read"
            ) from exc

    # -- apply ---------------------------------------------------------------

    def apply_preview(
        self, workspace_id: str, job_id: str, source_scenario_id: str
    ) -> ApplyPreview:
        context = self._apply_context(workspace_id, job_id, source_scenario_id)
        return ApplyPreview(
            source_scenario_id=source_scenario_id,
            source_config_fingerprint=config_fingerprint(context["source_config"]),
            pack_id=context["state"].pack.manifest.pack_id,
            pack_fingerprint=context["state"].pack.manifest.fingerprint,
            backtest_verdict=(context["state"].backtest or {}).get("verdict"),
            required_acknowledgements=context["required"],
            diff=pack_apply.config_diff(
                context["source_config"], context["result_config"]
            ),
            seed_files=sorted(context["state"].pack.seed_files),
            suggested_name=self._suggested_name(workspace_id, context),
        )

    def apply(self, workspace_id: str, job_id: str, request: ApplyRequest) -> Scenario:
        context = self._apply_context(workspace_id, job_id, request.source_scenario_id)
        state = context["state"]
        self._check_fingerprints(request, context)
        missing = [
            ack for ack in context["required"] if ack not in request.acknowledgements
        ]
        if missing:
            raise ParamFitError(
                422,
                "Explicit acknowledgement required before applying this pack.",
                missing_acknowledgements=missing,
            )
        existing = [s.name for s in self.storage.list_scenarios(workspace_id)]
        if request.name.lower() in {name.lower() for name in existing}:
            raise ParamFitError(
                409,
                "scenario name already exists",
                suggested_name=pack_apply.unique_name(request.name, existing),
            )
        _check_seed_settings(context["overrides"])
        create = ScenarioCreate(
            name=request.name,
            description=request.description,
            config_overrides=context["overrides"],
            provenance=self._apply_provenance(job_id, request, context),
        )
        pack_dir = self.jobs.pack_dir(workspace_id, job_id)
        scenario = pack_apply.create_pack_scenario(
            self.storage, workspace_id, create, pack_dir
        )
        if scenario is None:
            raise ParamFitError(404, "workspace not found")
        logger.info(
            "Applied pack %s from job %s as scenario %s",
            state.pack.manifest.pack_id,
            job_id,
            scenario.id,
        )
        return scenario

    # -- internals -----------------------------------------------------------

    def _apply_context(
        self, workspace_id: str, job_id: str, source_scenario_id: str
    ) -> dict[str, Any]:
        job = self.get(workspace_id, job_id)
        if job.status != "completed":
            raise ParamFitError(409, "only a completed job's pack can be applied")
        source = self._require_scenario(workspace_id, source_scenario_id)
        pack_dir = self.jobs.pack_dir(workspace_id, job_id)
        state = safe_read_pack_state(pack_dir)
        if state is None:
            raise ParamFitError(409, "this job's pack is missing or unreadable")
        blocking = [
            reason
            for reason in (job.result.stale if job.result else [])
            if reason.reason in ("history_changed", "pack_modified")
        ]
        if blocking:
            raise ParamFitError(
                409,
                "The pack is stale and cannot be applied.",
                stale=[reason.model_dump() for reason in blocking],
            )
        overrides = pack_apply.build_overrides(
            dict(source.config_overrides), state, pack_dir
        )
        thin = (job.result.summary if job.result else {}).get("thin_count")
        return {
            "job": job,
            "source": source,
            "state": state,
            "overrides": overrides,
            "source_config": self.storage.get_merged_config(workspace_id, source.id)
            or {},
            "result_config": self.storage.merge_overrides(workspace_id, overrides)
            or {},
            "required": pack_apply.required_acknowledgements(state, thin),
        }

    def _check_fingerprints(
        self, request: ApplyRequest, context: dict[str, Any]
    ) -> None:
        stale: list[dict[str, str]] = []
        if request.pack_fingerprint != context["state"].pack.manifest.fingerprint:
            stale.append(
                {
                    "reason": "pack_modified",
                    "message": "The pack changed since you reviewed it.",
                }
            )
        if request.source_config_fingerprint != config_fingerprint(
            context["source_config"]
        ):
            stale.append(
                {
                    "reason": "source_scenario_changed",
                    "message": (
                        f"Scenario '{context['source'].name}' changed since you "
                        "reviewed the diff. Review it again."
                    ),
                }
            )
        if stale:
            raise ParamFitError(
                409, "The reviewed inputs are stale; nothing was created.", stale=stale
            )

    def _apply_provenance(
        self, job_id: str, request: ApplyRequest, context: dict[str, Any]
    ) -> dict[str, Any]:
        manifest = context["state"].pack.manifest
        return {
            "source": "param_pack",
            "param_fit_job_id": job_id,
            "pack_id": manifest.pack_id,
            "pack_fingerprint": manifest.fingerprint,
            "source_digest": manifest.source_digest,
            "snapshot_years": list(manifest.snapshot_years),
            "source_scenario_id": request.source_scenario_id,
            "source_config_fingerprint": request.source_config_fingerprint,
            "backtest_verdict": (context["state"].backtest or {}).get("verdict"),
            "acknowledgements": sorted(set(request.acknowledgements)),
            "applied_at": datetime.now(timezone.utc).isoformat(),
        }

    def _suggested_name(self, workspace_id: str, context: dict[str, Any]) -> str:
        years = context["state"].pack.manifest.snapshot_years
        base = f"{context['source'].name} — fitted {years[0]}–{years[-1]}"
        existing = [s.name for s in self.storage.list_scenarios(workspace_id)]
        if base.lower() not in {name.lower() for name in existing}:
            return base[:100]
        return pack_apply.unique_name(base, existing)[:100]

    def _new_job(
        self,
        workspace_id: str,
        request: ParamFitRequest,
        history: HistorySet,
        scenario: Scenario,
        merged: dict[str, Any],
        split: Optional[SplitPreview],
    ) -> ParamFitJob:
        return ParamFitJob(
            job_id=f"fit_{uuid4().hex[:12]}",
            workspace_id=workspace_id,
            mode=request.mode,
            status="queued",
            created_at=datetime.now(timezone.utc),
            request=request,
            inputs=JobInputs(
                history_id=history.history_id,
                source_digest=history.source_digest,
                snapshots=history.snapshots,
                split=split,
                base_scenario_id=scenario.id,
                base_scenario_name=scenario.name,
                base_scenario_fingerprint=config_fingerprint(merged),
                moved_settings=moved_settings(request),
            ),
        )

    def _prepare_inputs(
        self, job: ParamFitJob, merged: dict[str, Any], scenario: Scenario
    ) -> JobPaths:
        """Snapshot the base scenario's effective config and seeds for the CLI."""
        _check_fit_config(merged)
        scenario_dir = self.storage._scenario_path(job.workspace_id, scenario.id)
        try:
            pack_seeds = apply_scenario_pack(merged, scenario_dir)
        except ScenarioPackError as exc:
            raise ParamFitError(422, str(exc)) from exc
        inputs = self.jobs.inputs_dir(job.workspace_id, job.job_id)
        inputs.mkdir(parents=True, exist_ok=True)
        base_config = inputs / "base_config.yaml"
        base_config.write_text(
            yaml.safe_dump(merged, default_flow_style=False, sort_keys=False),
            encoding="utf-8",
        )
        write_seeds(merged, inputs, pack_seeds)
        return JobPaths(
            history_files=self.history.files_dir(
                job.workspace_id, job.inputs.history_id
            ),
            base_config=base_config,
            seeds_dir=inputs / "seeds",
            pack_dir=self.jobs.pack_dir(job.workspace_id, job.job_id),
            work_dir=self.jobs.work_dir(job.workspace_id, job.job_id),
        )

    def _split_for(
        self, history: HistorySet, request: ParamFitRequest
    ) -> Optional[SplitPreview]:
        if request.mode != "backtest":
            return None
        option = next(
            item
            for item in history.splits
            if item.holdout_years == request.holdout_years
        )
        if option.split is None:
            raise ParamFitError(422, option.error or "invalid backtest split")
        return option.split

    def _claim(self, job: ParamFitJob) -> None:
        """Claim ``job``; only backtests wait for a slot, so only they queue.

        Fits are capped by ``max_concurrent_fits`` instead and refused with
        429 past it, like a full backtest queue.
        """
        if job.mode != "backtest":
            # A fit only reads census files and starts at once (no simulation
            # slot), up to its own cap on concurrently running fits.
            if not self.registry.try_start_capped(job.job_id, self.max_concurrent_fits):
                raise ParamFitError(
                    429,
                    "Too many fits are already running. Wait for one to "
                    "finish or cancel one before starting another.",
                )
            return
        if not self.registry.try_claim(
            job.job_id, lambda queued: not queue_capacity_exceeded(queued)
        ):
            raise ParamFitError(
                429,
                "Too many backtests are already queued. Wait for one to "
                "finish or cancel a queued backtest before starting another.",
            )

    def _has_active_backtest(self, workspace_id: str) -> bool:
        return any(
            job.mode == "backtest" and job.status not in TERMINAL_STATUSES
            for job in self._jobs(workspace_id)
        )

    def _jobs(self, workspace_id: str) -> list[ParamFitJob]:
        return [self._reconcile(job) for job in self.jobs.list_jobs(workspace_id)]

    def _reconciled(self, workspace_id: str, job_id: str) -> ParamFitJob:
        job = self.jobs.load(workspace_id, job_id)
        if job is None:
            raise ParamFitError(404, f"job {job_id} not found")
        return self._reconcile(job)

    def _reconcile(self, job: ParamFitJob) -> ParamFitJob:
        """A non-terminal job this process does not own was interrupted."""
        if job.status in TERMINAL_STATUSES or self.registry.owns(job.job_id):
            return job

        def _interrupt(target: ParamFitJob) -> None:
            # The worker may have finalized and released ownership since the
            # caller read job. Recheck the current record under the store lock
            # before changing status or deleting any output.
            if target.status in TERMINAL_STATUSES or self.registry.owns(target.job_id):
                return
            pid = self.jobs.recorded_process(target.workspace_id, target.job_id)
            if pid is not None:
                terminate_orphan(
                    pid,
                    target.job_id,
                    self.jobs.job_dir(target.workspace_id, target.job_id),
                )
                self.jobs.clear_process(target.workspace_id, target.job_id)
            self.jobs.remove_artifacts(target.workspace_id, target.job_id)
            target.status = "failed"
            target.completed_at = datetime.now(timezone.utc)
            target.error = JobError(
                kind="interrupted",
                message=(
                    "Studio stopped while this job was running. Start it again "
                    "to get a result."
                ),
                status=500,
            )

        updated = self.jobs.update(job.workspace_id, job.job_id, _interrupt)
        return updated or job

    def _result(self, job: ParamFitJob):
        pack_dir = self.jobs.checked_pack_dir(job.workspace_id, job.job_id)
        if pack_dir is None:
            raise PackError("the job's pack folder is a symbolic link")
        return load_result(
            job,
            pack_dir,
            current_history_digest=self.history.current_digest(
                job.workspace_id, job.inputs.history_id
            ),
            current_base_config=self.storage.get_merged_config(
                job.workspace_id, job.inputs.base_scenario_id
            ),
        )

    def _summary(self, job: ParamFitJob) -> ParamFitJobSummary:
        pack_id, verdict = (None, None)
        pack_dir = self.jobs.checked_pack_dir(job.workspace_id, job.job_id)
        if job.status == "completed" and pack_dir is not None:
            pack_id, verdict = pack_summary(pack_dir)
        return ParamFitJobSummary(
            job_id=job.job_id,
            mode=job.mode,
            status=job.status,
            created_at=job.created_at,
            completed_at=job.completed_at,
            history_id=job.inputs.history_id,
            snapshot_years=[snapshot.year for snapshot in job.inputs.snapshots],
            base_scenario_id=job.inputs.base_scenario_id,
            base_scenario_name=job.inputs.base_scenario_name,
            progress=job.progress,
            error=job.error,
            pack_id=pack_id,
            verdict=verdict,
        )

    def _prune(self, workspace_id: str) -> None:
        removed = self.jobs.prune_finished(
            workspace_id, self.max_jobs, protect=self.registry.owned()
        )
        if removed:
            logger.info("Pruned %d finished param-fit job(s)", len(removed))

    def _require_workspace(self, workspace_id: str) -> None:
        if self.storage.get_workspace(workspace_id) is None:
            raise ParamFitError(404, "workspace not found")

    def _require_scenario(self, workspace_id: str, scenario_id: str) -> Scenario:
        scenario = self.storage.get_scenario(workspace_id, scenario_id)
        if scenario is None:
            raise ParamFitError(404, f"scenario {scenario_id} not found")
        return scenario


def moved_settings(request: ParamFitRequest) -> dict[str, Any]:
    """Settings moved off their defaults, so a reviewer sees the dial was turned."""
    moved: dict[str, Any] = {}
    defaults = FitOptionsModel().model_dump()
    for key, value in request.fit_options.model_dump().items():
        if value != defaults[key]:
            moved[f"fit_options.{key}"] = value
    if request.mode == "backtest":
        default_thresholds = ThresholdsModel().model_dump()
        for family, pair in request.thresholds.model_dump().items():
            if pair != default_thresholds[family]:
                moved[f"thresholds.{family}"] = pair
    return moved
