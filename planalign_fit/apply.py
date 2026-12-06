"""Apply a fitted parameter pack to a simulation run.

``planalign simulate --params <pack>`` has to change two things: the seed CSVs
dbt loads, and the config values the orchestrator exports as dbt vars. Neither
may mutate the repository — a pack is evidence, not a commit — so applying one
builds an **overlay dbt project** whose ``seeds/`` is a private copy with the
pack's CSVs swapped in, and writes an **effective config** that deep-merges the
pack's fragment over the base config.

Everything downstream of config loading is untouched: the orchestrator receives
an ordinary config path and an ordinary ``--dbt-project-dir``, both of which it
already supports.
"""

from __future__ import annotations

import logging
import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import yaml

from planalign_core.path_ids import (
    PathIdError,
    child_path,
    is_path_id,
    replace_file_text,
    require_within,
)
from planalign_fit.pack import (
    PackError,
    PackManifest,
    ParameterPack,
    comment_text,
    deep_merge,
    load_pack,
    pack_errors,
    seed_path,
    verify_pack,
    _fingerprint,
)

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[1]
DBT_ROOT = REPO_ROOT / "dbt"
DEFAULT_WORKDIR = REPO_ROOT / "var" / "param_packs"

# Directories the overlay links back to the real project rather than copying:
# only seeds differ under a parameter pack.
LINKED_ENTRIES = (
    "analyses",
    "macros",
    "models",
    "snapshots",
    "tests",
    "packages.yml",
    "package-lock.yml",
    "dbt_packages",
)

CONFIG_FILENAME = "effective_config.yaml"
PROJECT_DIRNAME = "dbt_project"
SEEDS_DIRNAME = "seeds"


@dataclass(frozen=True)
class AppliedPack:
    """The materialized run inputs for one parameter pack."""

    manifest: PackManifest
    config_path: Path
    dbt_project_dir: Path
    workdir: Path
    fingerprint_verified: bool


def provenance_block(
    manifest: PackManifest,
    *,
    pack: ParameterPack | None = None,
    pack_dir: Path | None = None,
) -> dict[str, Any]:
    """The ``param_pack`` block stamped into the effective config.

    ``SimulationConfig`` keeps unknown top-level keys, and ``to_dbt_vars``
    ignores them, so this rides along without perturbing the config
    fingerprint — it is provenance, not a result-affecting input.
    """
    block: dict[str, Any] = {
        "pack_id": manifest.pack_id,
        "fingerprint": manifest.fingerprint,
        "fit_date": manifest.fit_date,
        "source_digest": manifest.source_digest,
        "snapshot_years": list(manifest.snapshot_years),
        # Whether the promotion hazard behind this run was fitted from the
        # client's history or is a retained default (#511). Rides the same
        # mechanism as the rest of the block: `to_dbt_vars` ignores unknown
        # top-level keys, so it reaches `run_metadata` without perturbing the
        # config fingerprint.
        "promotion_basis": manifest.promotion_basis,
    }
    if pack is not None and pack_dir is not None:
        backtest = _current_backtest(pack, pack_dir)
        if backtest is not None:
            block["backtest"] = backtest
    return block


def _current_backtest(pack: ParameterPack, pack_dir: Path) -> dict[str, Any] | None:
    path = pack_dir / "backtest" / "scorecard.json"
    try:
        if not path.is_file():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    provenance = payload.get("provenance")
    current_fingerprint = _fingerprint(
        pack.config_fragment, pack.seed_files, pack.manifest.source_digest
    )
    if (
        not isinstance(provenance, dict)
        or provenance.get("pack_fingerprint") != current_fingerprint
    ):
        return None
    fingerprint = payload.get("scorecard_fingerprint")
    verdict = payload.get("verdict")
    split = payload.get("split")
    holdout = split.get("holdout_years") if isinstance(split, dict) else None
    if not isinstance(fingerprint, str) or verdict not in {"pass", "warn", "fail"}:
        return None
    return {
        "scorecard_fingerprint": fingerprint,
        "verdict": verdict,
        "holdout_years": holdout,
    }


def pack_workdir(base: Path, pack_id: str) -> Path:
    """``base / pack_id``, once the id is valid and the path stays inside ``base``."""
    try:
        return child_path(base, pack_id, label="Pack id")
    except PathIdError as exc:
        raise PackError(str(exc)) from exc


def apply_pack(
    pack_dir: Path | str,
    base_config: Path | str,
    *,
    workdir: Optional[Path] = None,
    dbt_root: Optional[Path] = None,
    seeds_root: Optional[Path] = None,
    allow_unverified: bool = False,
) -> AppliedPack:
    """Materialize the config and dbt project a pack-backed run needs.

    ``seeds_root`` is the seed set the pack is layered over (default: the dbt
    project's own ``seeds/``). Pass the seed set the pack was fitted against
    so the overlay's bands and untouched seeds match the fit's priors (#588).

    A pack whose files no longer match its recorded fingerprint is refused
    unless ``allow_unverified`` is set; the result then reports
    ``fingerprint_verified=False``. Every problem with the pack, the base
    config or seeds, or the files written raises ``PackError``.
    """
    with pack_errors(f"applying the parameter pack in {pack_dir}"):
        return _apply_pack(
            Path(pack_dir),
            Path(base_config),
            workdir=workdir,
            project_root=dbt_root or DBT_ROOT,
            seeds_root=seeds_root,
            allow_unverified=allow_unverified,
        )


def _apply_pack(
    pack_dir: Path,
    base_config: Path,
    *,
    workdir: Optional[Path],
    project_root: Path,
    seeds_root: Optional[Path],
    allow_unverified: bool,
) -> AppliedPack:
    pack = load_pack(pack_dir)
    verified = verify_pack(pack)
    if not verified:
        _handle_unverified(pack, allow_unverified)

    root = (
        Path(workdir)
        if workdir
        else pack_workdir(DEFAULT_WORKDIR, pack.manifest.pack_id)
    )
    base_seeds = seeds_root or project_root / SEEDS_DIRNAME
    # Everything that can refuse the pack runs before the first write.
    config_text = _render_effective_config(pack, base_config, pack_dir)
    _check_seed_names(pack, base_seeds)
    config_path, overlay = _plan_targets(root)

    try:
        root.mkdir(parents=True, exist_ok=True)
        replace_file_text(config_path, config_text)
        _build_overlay_project(pack, overlay, project_root, base_seeds)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise PackError(f"Could not write the run inputs in {root}: {reason}") from exc

    return AppliedPack(
        manifest=pack.manifest,
        config_path=config_path,
        dbt_project_dir=overlay,
        workdir=root,
        fingerprint_verified=verified,
    )


def _inside(base: Path, path: Path) -> Path:
    try:
        return require_within(base, path)
    except PathIdError as exc:
        raise PackError(str(exc)) from exc


def _plan_targets(root: Path) -> tuple[Path, Path]:
    """The effective config and overlay paths, each a plain path inside ``root``."""
    config_path = _inside(root, root / CONFIG_FILENAME)
    overlay = _inside(root, root / PROJECT_DIRNAME)
    _inside(overlay, overlay / "dbt_project.yml")
    return config_path, overlay


def _check_seed_names(pack: ParameterPack, base_seeds: Path) -> None:
    """Each pack seed is a plain file name with a counterpart in ``base_seeds``.

    Base seeds are only read (``copytree`` follows links), so a base seed may
    be a symlink; the copies this module writes are checked separately.
    """
    for name in pack.seed_names():
        if not is_path_id(name):
            raise PackError(f"Pack seed name {name!r} is not a plain file name.")
        try:
            present = (base_seeds / name).is_file()
        except OSError as exc:
            raise PackError(
                f"Base seed '{name}' in {base_seeds} cannot be read: {exc.strerror}"
            ) from exc
        if not present:
            raise PackError(
                f"Pack seed '{name}' has no counterpart in {base_seeds}. "
                "The pack was fitted against a different seed set."
            )


def _handle_unverified(pack: ParameterPack, allow_unverified: bool) -> None:
    if not allow_unverified:
        raise PackError(
            f"Parameter pack {pack.manifest.pack_id} no longer matches its "
            "recorded fingerprint: its files were edited after fitting. Re-run "
            "`planalign fit` to produce a pack whose provenance holds."
        )
    logger.warning(
        "Parameter pack %s no longer matches its recorded fingerprint. The run "
        "proceeds with the files as they are on disk; treat the pack's "
        "provenance as unreliable.",
        pack.manifest.pack_id,
    )


def _render_effective_config(
    pack: ParameterPack, base_config: Path, pack_dir: Path
) -> str:
    base = _read_base_config(base_config)
    effective = deep_merge(base, pack.config_fragment)
    effective["param_pack"] = provenance_block(
        pack.manifest, pack=pack, pack_dir=pack_dir
    )
    header = (
        f"# Effective config: {comment_text(base_config)} + parameter pack "
        f"{comment_text(pack.manifest.pack_id)}\n"
        "# Generated by `planalign simulate --params`. Do not edit — rerun "
        "the command instead.\n"
    )
    return header + yaml.safe_dump(effective, default_flow_style=False, sort_keys=False)


def _read_base_config(base_config: Path) -> dict[str, Any]:
    try:
        if not base_config.is_file():
            raise PackError(f"Base config not found: {base_config}")
        with base_config.open("r", encoding="utf-8") as handle:
            base = yaml.safe_load(handle) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise PackError(f"Base config {base_config} cannot be read: {exc}") from exc
    if not isinstance(base, dict):
        raise PackError(f"Base config {base_config} must be a mapping of settings.")
    return base


def _build_overlay_project(
    pack: ParameterPack, overlay: Path, dbt_root: Path, base_seeds: Path
) -> None:
    """A dbt project identical to the real one except for its seeds."""
    overlay.mkdir(parents=True, exist_ok=True)
    shutil.copy2(dbt_root / "dbt_project.yml", overlay / "dbt_project.yml")
    for entry in LINKED_ENTRIES:
        _link(dbt_root / entry, overlay / entry)

    seeds = overlay / SEEDS_DIRNAME
    if seeds.is_symlink():
        seeds.unlink()
    if seeds.exists():
        shutil.rmtree(seeds)
    _copy_base_seeds(base_seeds, seeds)

    for name, text in pack.seed_files.items():
        seed_path(seeds, name).write_text(text, encoding="utf-8")


def _copy_base_seeds(base_seeds: Path, seeds: Path) -> None:
    """Copy the base seed set, naming the first seed file that cannot be copied."""
    try:
        shutil.copytree(base_seeds, seeds)
    except shutil.Error as exc:
        failures = exc.args[0] if exc.args and isinstance(exc.args[0], list) else []
        source = Path(failures[0][0]).name if failures else str(base_seeds)
        raise PackError(
            f"Base seed '{source}' in {base_seeds} cannot be copied; check that it "
            "exists and is not a broken link."
        ) from exc
    except OSError as exc:
        raise PackError(
            f"Base seeds in {base_seeds} cannot be copied: {exc.strerror}"
        ) from exc


def _link(source: Path, destination: Path) -> None:
    """Point ``destination`` at ``source`` so the overlay never copies models."""
    if not source.exists():
        return
    if destination.is_symlink():
        if destination.resolve() == source.resolve():
            return
        destination.unlink()
    elif destination.is_file():
        destination.unlink()
    elif destination.exists():
        shutil.rmtree(destination)
    destination.symlink_to(source, target_is_directory=source.is_dir())
