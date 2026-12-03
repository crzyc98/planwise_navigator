"""A minimal parameter pack inside a scenario folder, as Studio's apply leaves it."""

from __future__ import annotations

import json
from pathlib import Path

from planalign_fit.pack import PackManifest, ParameterPack, _fingerprint, write_pack

SOURCE_DIGEST = "test-source-digest"


def write_scenario_pack(
    scenario_dir: Path, seed_files: dict[str, str], *, recorded: bool = True
) -> Path:
    """Write ``scenario_dir/param_pack`` and return its seeds folder.

    With ``recorded``, ``scenario.json`` carries the provenance the apply
    endpoint writes, naming this pack's fingerprint.
    """
    fingerprint = _fingerprint({}, seed_files, SOURCE_DIGEST)
    manifest = PackManifest(
        pack_id="test-pack",
        fingerprint=fingerprint,
        fit_date="2026-01-01T00:00:00+00:00",
        planalign_version="0.0.0",
        snapshot_years=[2023, 2024],
        sources=[],
        source_digest=SOURCE_DIGEST,
        credibility_k=1.0,
        min_exposure=1.0,
        base_config="",
        base_seeds="",
    )
    write_pack(ParameterPack(manifest, {}, seed_files), scenario_dir / "param_pack")
    if recorded:
        record_applied_pack(scenario_dir, fingerprint)
    return scenario_dir / "param_pack" / "seeds"


def record_applied_pack(scenario_dir: Path, fingerprint: str) -> None:
    """Write a ``scenario.json`` whose provenance records a pack apply."""
    record = {
        "id": scenario_dir.name,
        "provenance": {"source": "param_pack", "pack_fingerprint": fingerprint},
    }
    (scenario_dir / "scenario.json").write_text(json.dumps(record), encoding="utf-8")
