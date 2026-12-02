"""Optimizer specification validation tests."""

from pathlib import Path

import pytest
import yaml

from planalign_optimizer.spec_io import OptimizerSpecError, load_spec
from planalign_optimizer.baseline import fingerprint_baseline, stale_baseline_warning
from planalign_orchestrator.config import load_simulation_config

pytestmark = pytest.mark.fast


def _write_spec(
    tmp_path: Path,
    *,
    lever_name: str = "auto_enrollment.default_deferral_rate",
    metric: str = "participation_rate",
    lever_count: int = 1,
) -> Path:
    levers = [
        {"name": lever_name, "kind": "continuous", "bounds": [0.03, 0.08]}
        for _ in range(lever_count)
    ]
    if lever_count > 1:
        names = list(
            __import__(
                "planalign_optimizer.design_space", fromlist=["LEVER_REGISTRY"]
            ).LEVER_REGISTRY
        )
        levers = [
            {"name": names[index], "kind": "continuous", "bounds": [0.01, 0.02]}
            for index in range(lever_count)
        ]
    payload = {
        "design_space": {"levers": levers},
        "objective": {"objectives": [{"metric": metric, "direction": "maximize"}]},
        "baseline": {"config_path": "config/simulation_config.yaml"},
    }
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    return path


def test_valid_two_lever_spec_loads(tmp_path: Path) -> None:
    path = _write_spec(tmp_path, lever_count=2)
    assert len(load_spec(path).design_space.levers) == 2


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [("lever", "unknown.lever"), ("metric", "unknown_metric")],
)
def test_unknown_values_are_named(tmp_path: Path, field: str, bad_value: str) -> None:
    kwargs = {"lever_name" if field == "lever" else "metric": bad_value}
    with pytest.raises(OptimizerSpecError, match=bad_value):
        load_spec(_write_spec(tmp_path, **kwargs))


def test_more_than_eight_levers_names_limit(tmp_path: Path) -> None:
    with pytest.raises(OptimizerSpecError, match="at most 8"):
        load_spec(_write_spec(tmp_path, lever_count=9))


def test_stale_baseline_warning_names_fingerprint_change(tmp_path: Path) -> None:
    config = load_simulation_config(
        "config/simulation_config.yaml", env_overrides=False
    )
    prior = tmp_path / "optimizer_results.json"
    prior.write_text(
        '{"baseline_config_fingerprint": "old-fingerprint"}', encoding="utf-8"
    )
    warning = stale_baseline_warning(config, prior)
    assert warning is not None
    assert "old-fingerpr" in warning
    assert fingerprint_baseline(config)[:12] in warning


def _write_discrete_spec(tmp_path: Path, choice_counts: list[int]) -> Path:
    names = [
        "employer_match.tier_1_rate",
        "employer_match.tier_2_rate",
        "employer_match.tier_3_rate",
        "employer_match.tier_1_cap",
        "employer_match.tier_2_cap",
        "employer_match.tier_3_cap",
        "auto_escalation.maximum_rate",
        "auto_enrollment.default_deferral_rate",
    ]
    levers = [
        {"name": name, "kind": "discrete", "choices": list(range(count))}
        for name, count in zip(names, choice_counts)
    ]
    payload = {
        "design_space": {"levers": levers},
        "objective": {
            "objectives": [{"metric": "participation_rate", "direction": "maximize"}]
        },
        "baseline": {"config_path": "config/simulation_config.yaml"},
    }
    path = tmp_path / "discrete.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    return path


def test_discrete_lever_over_choice_limit_is_named(tmp_path: Path) -> None:
    from planalign_optimizer.spec_io import MAX_LEVER_CHOICES

    path = _write_discrete_spec(tmp_path, [MAX_LEVER_CHOICES + 1])
    with pytest.raises(
        OptimizerSpecError,
        match=f"'employer_match.tier_1_rate' declares {MAX_LEVER_CHOICES + 1} "
        f"choices; at most {MAX_LEVER_CHOICES}",
    ):
        load_spec(path)


def test_discrete_grid_over_limit_is_rejected_without_building_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import itertools

    def _no_product(*args: object) -> object:
        raise AssertionError("the discrete grid must not be enumerated")

    monkeypatch.setattr(itertools, "product", _no_product)
    # 100**5 = 1e10 combinations: each lever is within its own limit.
    path = _write_discrete_spec(tmp_path, [100] * 5)
    with pytest.raises(OptimizerSpecError, match="span 10,000,000,000 combinations"):
        load_spec(path)


def test_largest_allowed_discrete_grid_loads(tmp_path: Path) -> None:
    # Eight levers with ten choices each is exactly MAX_DISCRETE_GRID_SIZE.
    spec = load_spec(_write_discrete_spec(tmp_path, [10] * 8))
    assert len(spec.design_space.levers) == 8
