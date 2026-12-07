"""Reading a workspace's stored promotion hazards."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from planalign_api.routers import promotion_hazard as router

pytestmark = [pytest.mark.fast]


def _stored(base_rate: object, multiplier: object) -> dict[str, Any]:
    return {
        "base_rate": base_rate,
        "level_dampener_factor": 0.9,
        "age_multipliers": [{"age_band": "25-34", "multiplier": multiplier}],
        "tenure_multipliers": [{"tenure_band": "0-1", "multiplier": 1}],
    }


def _read(stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Any:
    def no_defaults() -> None:
        raise AssertionError("the global defaults must not replace stored values")

    monkeypatch.setattr(router, "get_promotion_hazard_service", no_defaults)
    workspace = SimpleNamespace(base_config={"promotion_hazard": stored})
    storage = SimpleNamespace(get_workspace=lambda _id: workspace)
    return router.get_promotion_hazard_config("w", storage=storage)


@pytest.mark.parametrize(
    ("base_rate", "multiplier"),
    [(0.02, 1.4), ("0.02", "1.4"), (0, 1), ("0", "1")],
)
def test_stored_values_are_shown_whether_saved_as_numbers_or_text(
    base_rate: object, multiplier: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _read(_stored(base_rate, multiplier), monkeypatch)

    assert config.base.base_rate == float(base_rate)  # type: ignore[arg-type]
    assert config.age_multipliers[0].multiplier == float(multiplier)  # type: ignore[arg-type]
    assert config.tenure_multipliers[0].multiplier == 1.0


@pytest.mark.parametrize("bad", ["lots", True, None])
def test_values_that_are_not_numbers_still_fall_back_to_the_defaults(
    bad: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    defaults = object()
    service = SimpleNamespace(read_all=lambda: defaults)
    monkeypatch.setattr(router, "get_promotion_hazard_service", lambda: service)
    workspace = SimpleNamespace(base_config={"promotion_hazard": _stored(bad, 1.0)})
    storage = SimpleNamespace(get_workspace=lambda _id: workspace)

    assert router.get_promotion_hazard_config("w", storage=storage) is defaults
