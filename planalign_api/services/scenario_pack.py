"""Decide, once per run, whether a scenario's applied parameter pack is used (#588).

Applying a pack in Studio creates a scenario whose ``scenario.json`` records
the pack (``provenance.source == "param_pack"`` with its ``pack_fingerprint``)
and copies the pack to ``scenarios/<id>/param_pack/``. A run uses the pack's
seeds only when both are present and the folder still holds that same pack.
The run config carries the ``param_pack`` provenance block exactly when the
pack's seeds are used.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional

import yaml

if TYPE_CHECKING:
    from planalign_fit.pack import ParameterPack

logger = logging.getLogger(__name__)

PACK_DIRNAME = "param_pack"
PROVENANCE_KEY = "param_pack"
PACK_SOURCE = "param_pack"

PACK_CHANGED_MESSAGE = (
    "The parameter pack applied to this scenario has changed since it was "
    "applied or cannot be read. Apply the pack again from its fit job."
)
PACK_MISSING_MESSAGE = (
    "This scenario records an applied parameter pack, but the pack's files are "
    "not in this workspace (sync does not copy them), so the run uses the "
    "shipped seeds. Apply the pack again here to use its fitted seeds."
)

Warn = Callable[[str], None]


class ScenarioPackError(ValueError):
    """The scenario's pack folder no longer matches the recorded apply."""


def apply_scenario_pack(
    config: dict[str, Any], scenario_path: Path, warn: Optional[Warn] = None
) -> Optional[Path]:
    """Stamp or strip the run config's pack block; return the seeds to layer.

    Raises:
        ScenarioPackError: The recorded pack's folder was changed or is
            unreadable; the message asks for the pack to be applied again.
    """
    pack = resolve_scenario_pack(scenario_path, warn or _log_warning)
    if pack is None:
        config.pop(PROVENANCE_KEY, None)
        return None
    from planalign_fit.apply import provenance_block

    pack_dir = scenario_path / PACK_DIRNAME
    config[PROVENANCE_KEY] = provenance_block(
        pack.manifest, pack=pack, pack_dir=pack_dir
    )
    seeds = pack_dir / "seeds"
    return seeds if seeds.is_dir() else None


def resolve_scenario_pack(
    scenario_path: Path, warn: Optional[Warn] = None
) -> Optional[ParameterPack]:
    """The recorded, unchanged pack of a scenario, or None when none applies.

    A folder without a record is ignored. A record without a folder (what a
    sync pull leaves) runs on the shipped seeds and calls ``warn``.

    Raises:
        ScenarioPackError: A recorded pack's folder differs or is unreadable.
    """
    name = scenario_path.name
    pack_dir = scenario_path / PACK_DIRNAME
    has_folder = pack_dir.exists() or pack_dir.is_symlink()
    recorded = recorded_pack_fingerprint(scenario_path)
    if recorded is None:
        if has_folder:
            logger.warning(
                "Ignoring parameter pack in scenario %s: no applied pack is recorded",
                name,
            )
        return None
    if not has_folder:
        (warn or _log_warning)(PACK_MISSING_MESSAGE)
        return None
    return _verified_pack(pack_dir, recorded, name)


def recorded_pack_fingerprint(scenario_path: Path) -> Optional[str]:
    """``pack_fingerprint`` from the scenario record's pack-apply provenance."""
    try:
        record = json.loads((scenario_path / "scenario.json").read_text("utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Could not read scenario record %s: %s", scenario_path.name, exc)
        return None
    provenance = record.get("provenance") if isinstance(record, dict) else None
    if not isinstance(provenance, dict) or provenance.get("source") != PACK_SOURCE:
        return None
    fingerprint = provenance.get("pack_fingerprint")
    return fingerprint if isinstance(fingerprint, str) and fingerprint else None


def _verified_pack(pack_dir: Path, recorded: str, name: str) -> ParameterPack:
    from planalign_fit.pack import load_pack, verify_pack

    if pack_dir.is_symlink() or not pack_dir.is_dir():
        raise ScenarioPackError(PACK_CHANGED_MESSAGE)
    try:
        pack = load_pack(pack_dir)
        matches = pack.manifest.fingerprint == recorded and verify_pack(pack)
    except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
        logger.warning(
            "Could not read parameter pack of scenario %s: %s",
            name,
            type(exc).__name__,
        )
        raise ScenarioPackError(PACK_CHANGED_MESSAGE) from exc
    if not matches:
        logger.warning("Parameter pack of scenario %s differs from its apply", name)
        raise ScenarioPackError(PACK_CHANGED_MESSAGE)
    return pack


def _log_warning(message: str) -> None:
    logger.warning(message)
