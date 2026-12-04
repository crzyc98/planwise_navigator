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

from planalign_fit.pack import (
    PackError,
    PackManifest,
    ParameterPack,
    deep_merge,
    load_pack,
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
    if not path.is_file():
        return None
    try:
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


def apply_pack(
    pack_dir: Path | str,
    base_config: Path | str,
    *,
    workdir: Optional[Path] = None,
    dbt_root: Optional[Path] = None,
    seeds_root: Optional[Path] = None,
) -> AppliedPack:
    """Materialize the config and dbt project a pack-backed run needs.

    ``seeds_root`` is the seed set the pack is layered over (default: the dbt
    project's own ``seeds/``). Pass the seed set the pack was fitted against
    so the overlay's bands and untouched seeds match the fit's priors (#588).
    """
    pack = load_pack(pack_dir)
    verified = verify_pack(pack)
    if not verified:
        logger.warning(
            "Parameter pack %s no longer matches its recorded fingerprint — its "
            "files were edited after fitting. The run proceeds with the files as "
            "they are on disk; treat the pack's provenance as unreliable.",
            pack.manifest.pack_id,
        )

    root = Path(workdir) if workdir else DEFAULT_WORKDIR / pack.manifest.pack_id
    root.mkdir(parents=True, exist_ok=True)

    config_path = _write_effective_config(pack, Path(base_config), root, Path(pack_dir))
    project_dir = _build_overlay_project(
        pack, root, dbt_root or DBT_ROOT, seeds_root=seeds_root
    )

    return AppliedPack(
        manifest=pack.manifest,
        config_path=config_path,
        dbt_project_dir=project_dir,
        workdir=root,
        fingerprint_verified=verified,
    )


def _write_effective_config(
    pack: ParameterPack, base_config: Path, workdir: Path, pack_dir: Path
) -> Path:
    if not base_config.is_file():
        raise PackError(f"Base config not found: {base_config}")
    with base_config.open("r", encoding="utf-8") as handle:
        base = yaml.safe_load(handle) or {}

    effective = deep_merge(base, pack.config_fragment)
    effective["param_pack"] = provenance_block(
        pack.manifest, pack=pack, pack_dir=pack_dir
    )

    destination = workdir / CONFIG_FILENAME
    with destination.open("w", encoding="utf-8") as handle:
        handle.write(
            f"# Effective config: {base_config} + parameter pack "
            f"{pack.manifest.pack_id}\n"
            "# Generated by `planalign simulate --params`. Do not edit — rerun "
            "the command instead.\n"
        )
        yaml.safe_dump(effective, handle, default_flow_style=False, sort_keys=False)
    return destination


def _build_overlay_project(
    pack: ParameterPack,
    workdir: Path,
    dbt_root: Path,
    *,
    seeds_root: Optional[Path] = None,
) -> Path:
    """A dbt project identical to the real one except for its seeds."""
    base_seeds = seeds_root or dbt_root / SEEDS_DIRNAME
    overlay = workdir / PROJECT_DIRNAME
    overlay.mkdir(parents=True, exist_ok=True)
    shutil.copy2(dbt_root / "dbt_project.yml", overlay / "dbt_project.yml")
    for entry in LINKED_ENTRIES:
        _link(dbt_root / entry, overlay / entry)

    seeds = overlay / SEEDS_DIRNAME
    if seeds.is_symlink():
        seeds.unlink()
    if seeds.exists():
        shutil.rmtree(seeds)
    shutil.copytree(base_seeds, seeds)

    for name, text in pack.seed_files.items():
        target = seeds / name
        if not target.exists():
            raise PackError(
                f"Pack seed '{name}' has no counterpart in {base_seeds}. "
                "The pack was fitted against a different seed set."
            )
        target.write_text(text, encoding="utf-8")

    return overlay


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
