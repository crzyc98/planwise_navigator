"""Which JSON values the promotion hazard number fields accept."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from planalign_api.models.promotion_hazard import (
    PromotionHazardAgeMultiplier,
    PromotionHazardBase,
    PromotionHazardTenureMultiplier,
)

pytestmark = [pytest.mark.fast]


@pytest.mark.parametrize("value", ["1", "0", "2", "1.0", "1.5"])
def test_multipliers_accept_whole_and_decimal_numbers(value: str) -> None:
    age = PromotionHazardAgeMultiplier.model_validate_json(
        f'{{"age_band": "25-34", "multiplier": {value}}}'
    )
    tenure = PromotionHazardTenureMultiplier.model_validate(
        {
            "tenure_band": "0-1",
            "multiplier": float(value) if "." in value else int(value),
        }
    )
    assert age.multiplier == tenure.multiplier == float(value)
    assert isinstance(age.multiplier, float)


def test_base_rates_accept_whole_numbers() -> None:
    base = PromotionHazardBase.model_validate_json(
        '{"base_rate": 0, "level_dampener_factor": 1}'
    )
    assert (base.base_rate, base.level_dampener_factor) == (0.0, 1.0)


@pytest.mark.parametrize("value", ['"1.5"', "true", "null"])
def test_multipliers_refuse_text_and_booleans(value: str) -> None:
    with pytest.raises(ValidationError):
        PromotionHazardAgeMultiplier.model_validate_json(
            f'{{"age_band": "25-34", "multiplier": {value}}}'
        )
