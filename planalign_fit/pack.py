"""The fitted **parameter pack**: what a fit produces and a simulation consumes.

A pack is a directory, not a bundle format, so it can be diffed and reviewed::

    <pack>/
      manifest.json      provenance: pack id, fingerprint, fit date, source hashes
      parameters.yaml    config fragment, deep-merged over the base config
      seeds/*.csv        drop-in replacements for the dbt seeds it fits
      fit_report.md      sample sizes, confidence, and what could not be fitted

The seed CSVs keep the exact schema of the seeds they replace, so the overlay
project ``planalign simulate --params`` builds is a plain file swap. The
fingerprint covers the fragment and every seed byte, and lands in
``run_metadata`` for any run that uses the pack (extends Feature 109).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import shutil
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional, Sequence

import yaml
from pydantic import TypeAdapter

from _version import __version__
from planalign_core.path_ids import PathIdError, child_path, require_path_id
from planalign_fit.bands import (
    BandDefinitions,
    DEFERRAL_SEED_INCOME_SEGMENTS,
    INCOME_SEGMENTS,
)
from planalign_fit.models import FitResult, FittedValue, HazardFit
from planalign_fit.priors import (
    COMP_LEVERS_SEED,
    DEFERRAL_RATES_SEED,
    PROMOTION_AGE_SEED,
    PROMOTION_BASE_SEED,
    PROMOTION_TENURE_SEED,
    TERMINATION_AGE_SEED,
    TERMINATION_BASE_SEED,
    TERMINATION_TENURE_SEED,
    Priors,
)
from planalign_fit.snapshots import SnapshotSet

logger = logging.getLogger(__name__)

MANIFEST_FILENAME = "manifest.json"
PARAMETERS_FILENAME = "parameters.yaml"
REPORT_FILENAME = "fit_report.md"
DIAGNOSTICS_FILENAME = "diagnostics.json"
SEEDS_DIRNAME = "seeds"

# Enough precision for a rate, few enough digits to review by eye.
VALUE_PRECISION = 6


class PackError(ValueError):
    """A parameter pack could not be built, written, or read."""


@dataclass(frozen=True)
class SourceSnapshot:
    """One census file a fit consumed."""

    year: int
    filename: str
    sha256: str
    row_count: int


@dataclass(frozen=True)
class PackManifest:
    """Everything needed to say where a pack came from and reproduce it."""

    pack_id: str
    fingerprint: str
    fit_date: str
    planalign_version: str
    snapshot_years: list[int]
    sources: list[SourceSnapshot]
    source_digest: str
    credibility_k: float
    min_exposure: float
    base_config: str
    base_seeds: str
    # How the promotion rate was arrived at: measured / estimated / not_fitted.
    # Defaults to "measured" so packs written before #511 load unchanged.
    promotion_basis: str = "measured"
    # Only thresholds moved off their defaults, so a default run's manifest is
    # unchanged in substance and a moved dial is impossible to miss.
    thresholds: dict[str, float] = field(default_factory=dict)
    notes: str = ""
    unfittable: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        # The pack id names the pack's directory and appears in generated files.
        _check_pack_id(self.pack_id)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["sources"] = [asdict(s) for s in self.sources]
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "PackManifest":
        """Build a manifest from JSON, checking every field's type.

        Raises ``PackError`` for an invalid pack id and ``ValueError`` (a
        pydantic ``ValidationError``) for any other field of the wrong type.
        """
        known = set(cls.__dataclass_fields__)
        data = {k: v for k, v in dict(payload).items() if k in known}
        _check_pack_id(data.get("pack_id"))
        return _manifest_adapter().validate_python(data)


def _check_pack_id(value: object) -> None:
    try:
        require_path_id(value, label="Pack id")
    except PathIdError as exc:
        raise PackError(
            f"{exc} Re-run `planalign fit` to make a new pack, optionally "
            "with a --pack-id that follows this rule."
        ) from exc


@lru_cache(maxsize=1)
def _manifest_adapter() -> TypeAdapter[PackManifest]:
    return TypeAdapter(PackManifest)


@dataclass(frozen=True)
class ParameterPack:
    """A fitted pack in memory: provenance, config fragment, and seed files."""

    manifest: PackManifest
    config_fragment: dict[str, Any]
    seed_files: dict[str, str]

    def seed_names(self) -> list[str]:
        return sorted(self.seed_files)


def _round(value: float) -> float:
    return round(float(value), VALUE_PRECISION)


def _csv_text(fieldnames: Sequence[str], rows: Sequence[Mapping[str, Any]]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(fieldnames), lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buffer.getvalue()


def _multiplier_csv(key: str, values: Mapping[str, FittedValue]) -> str:
    return _csv_text(
        [key, "multiplier"],
        [
            {key: label, "multiplier": _round(value.value)}
            for label, value in values.items()
        ],
    )


def _termination_seeds(fit: HazardFit) -> dict[str, str]:
    constants = fit.level_constants
    return {
        TERMINATION_BASE_SEED: _csv_text(
            [
                "base_rate_for_new_hire",
                "level_discount_factor",
                "min_level_discount_multiplier",
            ],
            [
                {
                    "base_rate_for_new_hire": _round(fit.base_rate.value),
                    "level_discount_factor": constants["level_discount_factor"],
                    "min_level_discount_multiplier": constants[
                        "min_level_discount_multiplier"
                    ],
                }
            ],
        ),
        TERMINATION_AGE_SEED: _multiplier_csv("age_band", fit.age_multipliers),
        TERMINATION_TENURE_SEED: _multiplier_csv("tenure_band", fit.tenure_multipliers),
    }


def _promotion_seeds(fit: HazardFit) -> dict[str, str]:
    return {
        PROMOTION_BASE_SEED: _csv_text(
            ["base_rate", "level_dampener_factor"],
            [
                {
                    "base_rate": _round(fit.base_rate.value),
                    "level_dampener_factor": fit.level_constants[
                        "level_dampener_factor"
                    ],
                }
            ],
        ),
        PROMOTION_AGE_SEED: _multiplier_csv("age_band", fit.age_multipliers),
        PROMOTION_TENURE_SEED: _multiplier_csv("tenure_band", fit.tenure_multipliers),
    }


def _promotion_prior_seeds(priors: Priors) -> dict[str, str]:
    """The current promotion seeds, unchanged — used when nothing was fitted."""
    hazard = priors.promotion
    return {
        PROMOTION_BASE_SEED: _csv_text(
            ["base_rate", "level_dampener_factor"],
            [
                {
                    "base_rate": _round(hazard.base_rate),
                    "level_dampener_factor": hazard.level_constants[
                        "level_dampener_factor"
                    ],
                }
            ],
        ),
        PROMOTION_AGE_SEED: _csv_text(
            ["age_band", "multiplier"],
            [
                {"age_band": band, "multiplier": _round(value)}
                for band, value in hazard.age_multipliers.items()
            ],
        ),
        PROMOTION_TENURE_SEED: _csv_text(
            ["tenure_band", "multiplier"],
            [
                {"tenure_band": band, "multiplier": _round(value)}
                for band, value in hazard.tenure_multipliers.items()
            ],
        ),
    }


def _read_seed_rows(
    seeds_dir: Path, filename: str
) -> tuple[list[str], list[dict[str, str]]]:
    path = seeds_dir / filename
    if not path.is_file():
        raise PackError(f"Cannot build a pack without the base seed {path}")
    with path.open("r", newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        fieldnames = list(reader.fieldnames or [])
        return fieldnames, list(reader)


def _comp_levers_seed(seeds_dir: Path, merit: Mapping[int, FittedValue]) -> str:
    """Replace every ``merit_base`` value in comp_levers, leaving other levers alone."""
    fieldnames, rows = _read_seed_rows(seeds_dir, COMP_LEVERS_SEED)
    for row in rows:
        if (
            row.get("event_type") != "RAISE"
            or row.get("parameter_name") != "merit_base"
        ):
            continue
        try:
            level = int(row["job_level"])
        except (KeyError, TypeError, ValueError):
            continue
        fitted = merit.get(level)
        if fitted is not None:
            row["parameter_value"] = str(_round(fitted.value))
    return _csv_text(fieldnames, rows)


def _deferral_seed(
    seeds_dir: Path, rates: Mapping[tuple[str, str], FittedValue]
) -> str:
    """Replace every ``default_rate``, translating the seed's income spelling."""
    fieldnames, rows = _read_seed_rows(seeds_dir, DEFERRAL_RATES_SEED)
    translate = dict(zip(DEFERRAL_SEED_INCOME_SEGMENTS, INCOME_SEGMENTS))
    for row in rows:
        key = (
            row.get("age_segment", ""),
            translate.get(row.get("income_segment", ""), row.get("income_segment", "")),
        )
        fitted = rates.get(key)
        if fitted is not None:
            row["default_rate"] = str(_round(fitted.value))
    return _csv_text(fieldnames, rows)


def _nest(overrides: Mapping[str, FittedValue]) -> dict[str, Any]:
    """Turn dotted config paths into the nested mapping a YAML fragment needs."""
    fragment: dict[str, Any] = {}
    for path, fitted in sorted(overrides.items()):
        node = fragment
        keys = path.split(".")
        for key in keys[:-1]:
            node = node.setdefault(key, {})
            if not isinstance(node, dict):
                raise PackError(f"Conflicting config override path: {path}")
        node[keys[-1]] = _round(fitted.value)
    return fragment


def _fingerprint(
    config_fragment: Mapping[str, Any],
    seed_files: Mapping[str, str],
    source_digest: str,
) -> str:
    """SHA-256 over the pack's effective content — fragment, seeds, and sources."""
    payload = {
        "config_fragment": config_fragment,
        "seeds": {
            name: hashlib.sha256(text.encode("utf-8")).hexdigest()
            for name, text in sorted(seed_files.items())
        },
        "source_digest": source_digest,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_pack(
    *,
    result: FitResult,
    snapshot_set: SnapshotSet,
    priors: Priors,
    bands: BandDefinitions,
    credibility_k: float,
    min_exposure: float,
    pack_id: Optional[str] = None,
    notes: str = "",
    fit_date: Optional[datetime] = None,
    thresholds: Optional[Mapping[str, float]] = None,
) -> ParameterPack:
    """Assemble a pack from a completed fit. Writes nothing."""
    del bands  # cell grouping is already baked into the fitted values

    seed_files: dict[str, str] = {}
    if result.termination is not None:
        seed_files.update(_termination_seeds(result.termination))
    if result.promotion is not None:
        seed_files.update(_promotion_seeds(result.promotion))
    else:
        # The promotion hazard could not be fitted. Emit the priors rather than
        # omitting the files: `simulate --params` builds its overlay project by
        # swapping seeds in, so a missing seed would break the run. A pack with
        # a defaulted promotion hazard is still a valid, runnable pack — it
        # simply carries forward what was already configured.
        seed_files.update(_promotion_prior_seeds(priors))
    if result.merit_by_level:
        seed_files[COMP_LEVERS_SEED] = _comp_levers_seed(
            priors.seeds_dir, result.merit_by_level
        )
    if result.deferral_rates:
        seed_files[DEFERRAL_RATES_SEED] = _deferral_seed(
            priors.seeds_dir, result.deferral_rates
        )

    config_fragment = _nest(result.config_overrides)
    fingerprint = _fingerprint(config_fragment, seed_files, snapshot_set.source_digest)
    stamped = fit_date or datetime.now(timezone.utc)

    manifest = PackManifest(
        pack_id=pack_id or _default_pack_id(snapshot_set, stamped),
        fingerprint=fingerprint,
        fit_date=stamped.isoformat(),
        planalign_version=__version__,
        snapshot_years=list(snapshot_set.years),
        sources=[
            SourceSnapshot(
                year=s.year,
                filename=s.path.name,
                sha256=s.sha256,
                row_count=s.row_count,
            )
            for s in snapshot_set
        ],
        source_digest=snapshot_set.source_digest,
        credibility_k=credibility_k,
        min_exposure=min_exposure,
        base_config=str(priors.config_path),
        base_seeds=str(priors.seeds_dir),
        promotion_basis=(
            result.promotion_classification.basis.value
            if result.promotion_classification is not None
            else "measured"
        ),
        thresholds=dict(thresholds or {}),
        notes=notes,
        unfittable=[u.to_dict() for u in result.unfittable],
        warnings=list(result.warnings),
    )
    return ParameterPack(
        manifest=manifest, config_fragment=config_fragment, seed_files=seed_files
    )


def _default_pack_id(snapshot_set: SnapshotSet, stamped: datetime) -> str:
    years = snapshot_set.years
    return f"fit-{years[0]}-{years[-1]}-{stamped.strftime('%Y%m%dT%H%M%SZ')}"


def write_pack(
    pack: ParameterPack,
    output_dir: Path | str,
    *,
    report: str = "",
    force: bool = False,
    diagnostics: Optional[Mapping[str, Any]] = None,
) -> Path:
    """Materialize a pack on disk. Refuses to overwrite unless ``force``.

    ``diagnostics`` (see :mod:`planalign_fit.diagnostics`) is written as
    ``diagnostics.json`` when given. It describes the fit and is deliberately
    outside the fingerprint, which covers only what a run consumes.
    """
    destination = Path(output_dir)
    seeds_dir = destination / SEEDS_DIRNAME
    seed_paths = {name: seed_path(seeds_dir, name) for name in pack.seed_files}
    # Rendered before anything is removed or written.
    extras = {REPORT_FILENAME: report} if report else {}
    if diagnostics is not None:
        extras[DIAGNOSTICS_FILENAME] = (
            json.dumps(diagnostics, indent=2, sort_keys=True, allow_nan=False) + "\n"
        )
    try:
        _write_pack_files(pack, destination, seed_paths, force=force, extras=extras)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise PackError(f"Could not write the pack to {destination}: {reason}") from exc
    return destination


def _write_pack_files(
    pack: ParameterPack,
    destination: Path,
    seed_paths: Mapping[str, Path],
    *,
    force: bool,
    extras: Mapping[str, str],
) -> None:
    if destination.exists() and any(destination.iterdir()):
        if not force:
            raise PackError(
                f"{destination} already exists and is not empty. Pass --force to "
                "replace it, or choose a new output directory."
            )
        shutil.rmtree(destination)

    (destination / SEEDS_DIRNAME).mkdir(parents=True, exist_ok=True)

    (destination / MANIFEST_FILENAME).write_text(
        json.dumps(pack.manifest.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (destination / PARAMETERS_FILENAME).write_text(
        _render_fragment(pack), encoding="utf-8"
    )
    for name, text in pack.seed_files.items():
        seed_paths[name].write_text(text, encoding="utf-8")
    for filename, text in extras.items():
        (destination / filename).write_text(text, encoding="utf-8")


def seed_path(seeds_dir: Path, name: str) -> Path:
    """``seeds_dir / name`` once ``name`` is a plain file name directly inside it."""
    try:
        return child_path(seeds_dir, name, label="Seed file")
    except PathIdError as exc:
        raise PackError(str(exc)) from exc


def comment_text(value: object) -> str:
    """``value`` as text that stays on one ``#`` comment line.

    Line breaks and other non-printable characters (tab excepted) become
    spaces, so the generated YAML file always loads.
    """
    return "".join(
        char if char.isprintable() or char == "\t" else " " for char in str(value)
    )


def _render_fragment(pack: ParameterPack) -> str:
    manifest = pack.manifest
    header = (
        "# Fitted parameter pack — config fragment\n"
        f"# pack_id:     {comment_text(manifest.pack_id)}\n"
        f"# fingerprint: {comment_text(manifest.fingerprint)}\n"
        f"# fitted:      {comment_text(manifest.fit_date)} from "
        f"{comment_text(', '.join(str(y) for y in manifest.snapshot_years))}\n"
        "#\n"
        "# Deep-merged over the base config by `planalign simulate --params`.\n"
        "# Every value here was fitted from the source snapshots; anything absent\n"
        "# kept its base-config value (see fit_report.md).\n"
    )
    body = yaml.safe_dump(
        pack.config_fragment, default_flow_style=False, sort_keys=True
    )
    return header + body


def load_pack(pack_dir: Path | str) -> ParameterPack:
    """Read a pack written by :func:`write_pack`.

    Every problem reading the pack raises :class:`PackError`.
    """
    root = Path(pack_dir)
    return ParameterPack(
        manifest=_read_manifest(root),
        config_fragment=_read_fragment(root),
        seed_files=_read_seeds(root),
    )


def _read_manifest(root: Path) -> PackManifest:
    manifest_path = root / MANIFEST_FILENAME
    try:
        if not manifest_path.is_file():
            raise PackError(
                f"{root} is not a parameter pack: no {MANIFEST_FILENAME}. Point "
                "--params at a directory produced by `planalign fit`."
            )
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise PackError(f"Corrupt manifest in {manifest_path}: not an object")
        return PackManifest.from_dict(payload)
    except PackError:
        raise
    except OSError as exc:
        raise PackError(_unreadable(MANIFEST_FILENAME, exc)) from exc
    except (TypeError, ValueError) as exc:
        raise PackError(f"Corrupt manifest in {manifest_path}: {exc}") from exc


def _read_fragment(root: Path) -> dict[str, Any]:
    fragment_path = root / PARAMETERS_FILENAME
    try:
        if not fragment_path.is_file():
            return {}
        fragment = yaml.safe_load(fragment_path.read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise PackError(_unreadable(PARAMETERS_FILENAME, exc)) from exc
    if not isinstance(fragment, dict) or not _is_plain_json(fragment):
        raise PackError(
            f"The parameter pack's {PARAMETERS_FILENAME} must map text keys to "
            "numbers, text, true/false, lists or nested maps. Re-run "
            "`planalign fit` to make a new pack."
        )
    return fragment


def _is_plain_json(value: dict[str, Any]) -> bool:
    """Whether ``value`` survives a JSON round trip unchanged.

    The fingerprint is computed over the JSON form, so dates, non-text keys,
    NaN and other values JSON cannot hold exactly are refused here.
    """
    try:
        text = json.dumps(value, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError):
        return False
    return bool(json.loads(text) == value)


def _read_seeds(root: Path) -> dict[str, str]:
    seeds_dir = root / SEEDS_DIRNAME
    try:
        if not seeds_dir.is_dir():
            return {}
        paths = sorted(seeds_dir.glob("*.csv"))
    except OSError as exc:
        raise PackError(_unreadable(SEEDS_DIRNAME, exc)) from exc
    seeds: dict[str, str] = {}
    for path in paths:
        try:
            seeds[path.name] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            name = f"{SEEDS_DIRNAME}/{path.name}"
            raise PackError(_unreadable(name, exc)) from exc
    return seeds


@contextmanager
def pack_errors(what: str) -> Iterator[None]:
    """Report file and data errors met while ``what`` as ``PackError``.

    A backstop for entry points that read or apply a pack: the specific
    checks above raise clearer ``PackError`` messages first. The original
    error is logged with its traceback so a fault in our own code stays
    visible.
    """
    try:
        yield
    except PackError:
        raise
    except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
        logger.exception("Unexpected error while %s", what)
        raise PackError(f"Unexpected error while {what}: {exc}") from exc


def _unreadable(name: str, exc: Exception) -> str:
    """Why a file in the pack cannot be read, naming it relative to the pack."""
    if isinstance(exc, UnicodeDecodeError):
        reason = "it is not UTF-8 text"
    elif isinstance(exc, yaml.YAMLError):
        reason = "it is not valid YAML"
    elif isinstance(exc, OSError) and exc.strerror:
        reason = exc.strerror
    else:
        reason = type(exc).__name__
    return (
        f"The parameter pack's {name} cannot be read: {reason}. Re-run "
        "`planalign fit` to make a new pack."
    )


def verify_pack(pack: ParameterPack) -> bool:
    """True when the pack's content still hashes to its recorded fingerprint."""
    return (
        _fingerprint(pack.config_fragment, pack.seed_files, pack.manifest.source_digest)
        == pack.manifest.fingerprint
    )


def deep_merge(base: dict[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively merge ``overlay`` into a copy of ``base``; overlay wins."""
    merged = dict(base)
    for key, value in overlay.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, Mapping):
            merged[key] = deep_merge(current, value)
        else:
            merged[key] = value
    return merged
