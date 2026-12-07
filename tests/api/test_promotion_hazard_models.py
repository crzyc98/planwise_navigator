"""Which JSON values the promotion hazard number fields accept."""

from __future__ import annotations

import pytest
from pydantic import BaseModel, ValidationError

from planalign_api.models.promotion_hazard import (
    PromotionHazardAgeMultiplier,
    PromotionHazardBase,
    PromotionHazardTenureMultiplier,
)

pytestmark = [pytest.mark.fast]

# model, the number field under test, and the JSON for its other fields
_FIELDS: list[tuple[type[BaseModel], str, str]] = [
    (PromotionHazardAgeMultiplier, "multiplier", '"age_band": "25-34"'),
    (PromotionHazardTenureMultiplier, "multiplier", '"tenure_band": "0-1"'),
    (PromotionHazardBase, "base_rate", '"level_dampener_factor": 0.5'),
    (PromotionHazardBase, "level_dampener_factor", '"base_rate": 0.5'),
]


def _body(field: str, rest: str, value: str) -> str:
    return f'{{{rest}, "{field}": {value}}}'


@pytest.mark.parametrize(("model", "field", "rest"), _FIELDS)
@pytest.mark.parametrize("value", ["1", "0", "1.0", "0.5"])
def test_number_fields_accept_whole_and_decimal_numbers(
    model: type[BaseModel], field: str, rest: str, value: str
) -> None:
    stored = getattr(model.model_validate_json(_body(field, rest, value)), field)
    assert isinstance(stored, float)
    assert stored == float(value)


@pytest.mark.parametrize(("model", "field", "rest"), _FIELDS)
@pytest.mark.parametrize("value", ['"0.5"', "true"])
def test_number_fields_refuse_text_and_booleans(
    model: type[BaseModel], field: str, rest: str, value: str
) -> None:
    with pytest.raises(ValidationError):
        model.model_validate_json(_body(field, rest, value))


@pytest.mark.parametrize(("model", "field", "rest"), _FIELDS)
def test_number_fields_accept_a_whole_number_from_a_parsed_body(
    model: type[BaseModel], field: str, rest: str
) -> None:
    other_key, other_value = rest.replace('"', "").split(": ")
    parsed = {other_key: _as_python(other_value), field: 1}
    assert isinstance(getattr(model.model_validate(parsed), field), float)


def _as_python(text: str) -> str | float:
    try:
        return float(text)
    except ValueError:
        return text


@pytest.mark.parametrize(("model", "field", "rest"), _FIELDS[:2])
@pytest.mark.parametrize("value", ["2", "1.5"])
def test_multipliers_may_be_above_one(
    model: type[BaseModel], field: str, rest: str, value: str
) -> None:
    stored = getattr(model.model_validate_json(_body(field, rest, value)), field)
    assert stored == float(value)
