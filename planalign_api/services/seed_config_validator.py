"""
Seed Configuration Validator

Pure validation logic for seed-based configurations (promotion hazard, age bands, tenure bands).
No database access, no file I/O - just validation rules.

Usage:
    from planalign_api.services.seed_config_validator import validate_seed_configs

    errors = validate_seed_configs(config_overrides)
    if errors:
        # Handle validation errors
        for err in errors:
            print(f"{err.section}.{err.field}: {err.message}")
"""

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, TypeGuard

MAX_BAND_LABEL_LENGTH = 50
# Bands have no fixed count; this bounds one multiplier list.
MAX_MULTIPLIER_ROWS = 50


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in value)


@dataclass
class SeedConfigValidationError:
    """Structured validation error for seed configurations."""

    section: str  # e.g., "promotion_hazard", "age_bands", "tenure_bands"
    field: str  # e.g., "base_rate", "level_dampener_factor", "band_3"
    message: str  # Human-readable error message


_SECTION = "promotion_hazard"


def _is_number(value: object) -> TypeGuard[int | float]:
    """A finite int or float that fits in a float; booleans are not numbers."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an int beyond the float range
        return False


def _number_from_text(value: object) -> object:
    """``value`` as a float when it is text holding a finite number."""
    if not isinstance(value, str) or "_" in value or not value.isascii():
        return value
    try:
        number = float(value)
    except ValueError:
        return value
    return number if math.isfinite(number) else value


def _rows_with_numbers(rows: object) -> object:
    if not isinstance(rows, list):
        return rows
    return [
        (
            {**row, "multiplier": _number_from_text(row["multiplier"])}
            if isinstance(row, dict) and "multiplier" in row
            else row
        )
        for row in rows
    ]


def read_stored_hazard_numbers(config: Dict[str, Any]) -> Dict[str, Any]:
    """``config`` with promotion hazard numbers that were stored as text read as numbers.

    A hand-edited or older workspace can hold ``base_rate: "0.02"``. Saving
    refuses text, so without this the settings page could not be saved and
    runs could not start until every such value was retyped. Anything that is
    not a finite number is left as it is for the checks to report. ``config``
    is not changed.
    """
    hazard = config.get(_SECTION) if isinstance(config, dict) else None
    if not isinstance(hazard, dict):
        return config
    read = dict(hazard)
    for key in ("base_rate", "level_dampener_factor"):
        if key in read:
            read[key] = _number_from_text(read[key])
    for key in ("age_multipliers", "tenure_multipliers"):
        if key in read:
            read[key] = _rows_with_numbers(read[key])
    return {**config, _SECTION: read}


def band_label_problem(label: object) -> Optional[str]:
    """Why ``label`` can't be a band label, or None when it can."""
    if not isinstance(label, str) or "'" in label:
        return "must be text without single quotes"
    if _has_control_chars(label):
        return "must not contain control characters"
    if len(label) > MAX_BAND_LABEL_LENGTH:
        return f"must be at most {MAX_BAND_LABEL_LENGTH} characters"
    return None


def _ph_error(field: str, message: str) -> SeedConfigValidationError:
    return SeedConfigValidationError(section=_SECTION, field=field, message=message)


def _validate_rate(config: dict, field: str) -> List[SeedConfigValidationError]:
    value = config.get(field)
    if value is None:
        return [_ph_error(field, f"{field} is required")]
    if not _is_number(value):
        return [_ph_error(field, f"{field} must be a number")]
    if not 0.0 <= value <= 1.0:
        return [_ph_error(field, f"{field} must be between 0.0 and 1.0, got {value}")]
    return []


def _multiplier_value_errors(
    value: object, field: str
) -> List[SeedConfigValidationError]:
    if value is None:
        return [_ph_error(field, "multiplier is required")]
    if not _is_number(value):
        return [_ph_error(field, "multiplier must be a number")]
    if value < 0:
        return [_ph_error(field, f"multiplier must be >= 0, got {value}")]
    return []


def _multiplier_row_errors(
    row: dict, field: str, label_key: str, seen: Set[str]
) -> List[SeedConfigValidationError]:
    errors = _multiplier_value_errors(row.get("multiplier"), f"{field}.multiplier")
    label_field = f"{field}.{label_key}"
    if label_key not in row:
        return [*errors, _ph_error(label_field, f"{label_key} is required")]
    label = row[label_key]
    problem = band_label_problem(label)
    if problem:
        errors.append(_ph_error(label_field, f"{label_key} {problem}"))
    elif label in seen:
        errors.append(_ph_error(label_field, f"{label_key} '{label}' is listed twice"))
    else:
        seen.add(label)
    return errors


def _validate_multipliers(
    config: dict, list_field: str, label_key: str
) -> List[SeedConfigValidationError]:
    """Check one multiplier list: shape, row count, labels and values."""
    rows = config.get(list_field)
    if rows is None:
        return [_ph_error(list_field, f"{list_field} is required")]
    if not isinstance(rows, list):
        return [_ph_error(list_field, f"{list_field} must be a list")]
    if len(rows) > MAX_MULTIPLIER_ROWS:
        return [
            _ph_error(
                list_field, f"{list_field} must have at most {MAX_MULTIPLIER_ROWS} rows"
            )
        ]
    errors: List[SeedConfigValidationError] = []
    seen: Set[str] = set()
    for idx, row in enumerate(rows):
        field = f"{list_field}[{idx}]"
        if not isinstance(row, dict):
            errors.append(_ph_error(field, f"Each {list_field[:-1]} must be a dict"))
            continue
        errors.extend(_multiplier_row_errors(row, field, label_key, seen))
    return errors


def validate_promotion_hazard(config: dict) -> List[SeedConfigValidationError]:
    """
    Validate promotion hazard configuration.

    Args:
        config: Dict with keys:
            - base_rate: float (0.0-1.0)
            - level_dampener_factor: float (0.0-1.0)
            - age_multipliers: list of {age_band: str, multiplier: float}
            - tenure_multipliers: list of {tenure_band: str, multiplier: float}

    Band labels follow the band label rules and appear once per list; each
    list holds at most ``MAX_MULTIPLIER_ROWS`` rows. Numbers must be finite.

    Returns:
        List of validation errors (empty if valid)
    """
    return [
        *_validate_rate(config, "base_rate"),
        *_validate_rate(config, "level_dampener_factor"),
        *_validate_multipliers(config, "age_multipliers", "age_band"),
        *_validate_multipliers(config, "tenure_multipliers", "tenure_band"),
    ]


def validate_bands(bands: list, band_type: str) -> List[SeedConfigValidationError]:
    """
    Validate age or tenure band configuration.

    Args:
        bands: List of dicts with keys:
            - band_id: str
            - band_label: str
            - min_value: float
            - max_value: float
            - display_order: int
        band_type: "age" or "tenure" (for error messages)

    Returns:
        List of validation errors (empty if valid)
    """
    errors = []
    section = f"{band_type}_bands"

    # At least one band required
    if not bands:
        errors.append(
            SeedConfigValidationError(
                section=section,
                field="bands",
                message=f"At least one {band_type} band is required",
            )
        )
        return errors

    if not isinstance(bands, list):
        errors.append(
            SeedConfigValidationError(
                section=section, field="bands", message="bands must be a list"
            )
        )
        return errors

    # Validate each band structure
    for idx, band in enumerate(bands):
        if not isinstance(band, dict):
            errors.append(
                SeedConfigValidationError(
                    section=section,
                    field=f"band[{idx}]",
                    message="Each band must be a dict",
                )
            )
            continue

        # Required fields
        for field in [
            "band_id",
            "band_label",
            "min_value",
            "max_value",
            "display_order",
        ]:
            if field not in band:
                errors.append(
                    SeedConfigValidationError(
                        section=section,
                        field=f"band[{idx}].{field}",
                        message=f"{field} is required",
                    )
                )

        label_problem = band_label_problem(band.get("band_label", ""))
        if label_problem:
            errors.append(
                SeedConfigValidationError(
                    section=section,
                    field=f"band[{idx}].band_label",
                    message=f"band_label {label_problem}",
                )
            )

        # Validate min_value < max_value
        min_val = band.get("min_value")
        max_val = band.get("max_value")

        if min_val is not None and max_val is not None:
            if not isinstance(min_val, (int, float)):
                errors.append(
                    SeedConfigValidationError(
                        section=section,
                        field=f"band[{idx}].min_value",
                        message="min_value must be a number",
                    )
                )
            elif not isinstance(max_val, (int, float)):
                errors.append(
                    SeedConfigValidationError(
                        section=section,
                        field=f"band[{idx}].max_value",
                        message="max_value must be a number",
                    )
                )
            elif max_val <= min_val:
                errors.append(
                    SeedConfigValidationError(
                        section=section,
                        field=f"band[{idx}]",
                        message=f"max_value ({max_val}) must be greater than min_value ({min_val})",
                    )
                )

    # If there were structural errors, return early before checking gaps/overlaps
    if errors:
        return errors

    # Sort bands by min_value for gap/overlap checking
    sorted_bands = sorted(bands, key=lambda b: b["min_value"])

    # First band must start at 0
    if sorted_bands[0]["min_value"] != 0:
        errors.append(
            SeedConfigValidationError(
                section=section,
                field="band[0].min_value",
                message=f"First {band_type} band must start at 0, got {sorted_bands[0]['min_value']}",
            )
        )

    # Check for gaps and overlaps between consecutive bands
    for i in range(len(sorted_bands) - 1):
        current_band = sorted_bands[i]
        next_band = sorted_bands[i + 1]

        current_max = current_band["max_value"]
        next_min = next_band["min_value"]

        if current_max < next_min:
            # Gap detected
            errors.append(
                SeedConfigValidationError(
                    section=section,
                    field=f"band[{i}]-band[{i+1}]",
                    message=f"Gap detected: band ending at {current_max} and band starting at {next_min}",
                )
            )
        elif current_max > next_min:
            # Overlap detected
            errors.append(
                SeedConfigValidationError(
                    section=section,
                    field=f"band[{i}]-band[{i+1}]",
                    message=f"Overlap detected: band ending at {current_max} overlaps band starting at {next_min}",
                )
            )

    return errors


_HAZARD_BAND_LISTS = (
    ("age", "age_multipliers", "age_band", "age_bands"),
    ("tenure", "tenure_multipliers", "tenure_band", "tenure_bands"),
)


def _text_labels(rows: object, key: str) -> Optional[List[str]]:
    """The text labels under ``key`` in ``rows``, or None when it is not a list."""
    if not isinstance(rows, list):
        return None
    labels = [row.get(key) for row in rows if isinstance(row, dict)]
    return [label for label in labels if isinstance(label, str)]


def band_label_mismatches(
    band_type: str, band_labels: List[str], row_labels: List[str]
) -> List[str]:
    """One message per band without a multiplier row and per row without a band.

    Promotions join on the label, so nobody in a band without a row is promoted.
    """
    missing = [label for label in band_labels if label not in row_labels]
    extra = [label for label in row_labels if label not in band_labels]
    return [
        *(
            f"{band_type} band '{label}' has no promotion multiplier, "
            "so nobody in it is promoted"
            for label in missing
        ),
        *(
            f"promotion multiplier '{label}' matches no {band_type} band"
            for label in extra
        ),
    ]


def hazard_band_mismatches(config: dict) -> List[SeedConfigValidationError]:
    """Promotion hazard rows and bands in ``config`` whose labels do not pair up.

    Compares only the lists ``config`` holds; an absent section falls back to
    defaults that this function does not read.
    """
    hazard = config.get(_SECTION)
    if not isinstance(hazard, dict):
        return []
    errors: List[SeedConfigValidationError] = []
    for band_type, list_field, label_key, bands_key in _HAZARD_BAND_LISTS:
        row_labels = _text_labels(hazard.get(list_field), label_key)
        band_labels = _text_labels(config.get(bands_key), "band_label")
        if row_labels is None or band_labels is None:
            continue
        errors.extend(
            _ph_error(list_field, message)
            for message in band_label_mismatches(band_type, band_labels, row_labels)
        )
    return errors


def new_hazard_band_mismatches(
    before: Optional[dict], after: Optional[dict]
) -> List[SeedConfigValidationError]:
    """Label mismatches in ``after`` that ``before`` did not already have.

    A config saved before this check can hold mismatches. Saving it again is
    allowed, so calibration and other flows that re-save a whole config keep
    working; a save may not add a mismatch.
    """
    if after is None:
        return []
    known = {(e.field, e.message) for e in hazard_band_mismatches(before or {})}
    return [
        e for e in hazard_band_mismatches(after) if (e.field, e.message) not in known
    ]


def seed_errors_for_client(
    errors: List[SeedConfigValidationError],
) -> List[Dict[str, str]]:
    """Errors as plain dicts, ready for a JSON response."""
    return [
        {"section": e.section, "field": e.field, "message": e.message} for e in errors
    ]


def describe_seed_errors(errors: List[SeedConfigValidationError]) -> str:
    """Errors as one line, ``section.field: message`` joined by semicolons."""
    return "; ".join(f"{e.section}.{e.field}: {e.message}" for e in errors)


def validate_seed_configs(config_overrides: dict) -> List[SeedConfigValidationError]:
    """
    Validate all seed-based configurations.

    Only validates sections that are present in config_overrides.
    Absent sections are allowed (fallback to defaults).

    Args:
        config_overrides: Dict with optional keys:
            - promotion_hazard: dict
            - age_bands: list
            - tenure_bands: list

    Returns:
        Combined list of validation errors from all present sections
    """
    errors = []

    # Validate promotion_hazard if present
    if "promotion_hazard" in config_overrides:
        promotion_hazard = config_overrides["promotion_hazard"]
        if not isinstance(promotion_hazard, dict):
            errors.append(
                SeedConfigValidationError(
                    section="promotion_hazard",
                    field="promotion_hazard",
                    message="promotion_hazard must be a dict",
                )
            )
        else:
            errors.extend(validate_promotion_hazard(promotion_hazard))

    # Validate age_bands if present
    if "age_bands" in config_overrides:
        age_bands = config_overrides["age_bands"]
        errors.extend(validate_bands(age_bands, "age"))

    # Validate tenure_bands if present
    if "tenure_bands" in config_overrides:
        tenure_bands = config_overrides["tenure_bands"]
        errors.extend(validate_bands(tenure_bands, "tenure"))

    return errors
