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


def test_large_discrete_grid_is_allowed(tmp_path: Path) -> None:
    # 100**8 = 1e16 combinations: only the per-lever limit applies.
    spec = load_spec(_write_discrete_spec(tmp_path, [100] * 8))
    assert len(spec.design_space.levers) == 8


def _spec_payload(levers: list[dict], constraints: list[dict] | None = None) -> dict:
    return {
        "design_space": {"levers": levers},
        "objective": {
            "objectives": [{"metric": "participation_rate", "direction": "maximize"}],
            "constraints": constraints or [],
        },
        "baseline": {"config_path": "config/simulation_config.yaml"},
    }


def test_huge_lever_list_is_rejected_by_the_model_quickly() -> None:
    import time

    from planalign_optimizer.spec_io import parse_spec

    lever = {"name": "auto_escalation.enabled", "kind": "discrete", "choices": [True]}
    started = time.perf_counter()
    with pytest.raises(OptimizerSpecError, match="at most 8 items"):
        parse_spec(_spec_payload([lever] * 15_000))
    assert time.perf_counter() - started < 10.0


def test_duplicate_lever_names_are_still_named() -> None:
    from planalign_optimizer.spec_io import parse_spec

    lever = {"name": "auto_escalation.enabled", "kind": "discrete", "choices": [True]}
    with pytest.raises(OptimizerSpecError, match="duplicate lever name"):
        parse_spec(_spec_payload([lever, lever]))


def test_constraint_count_is_bounded() -> None:
    from planalign_optimizer.models import MAX_CONSTRAINTS
    from planalign_optimizer.spec_io import parse_spec

    lever = {"name": "auto_escalation.enabled", "kind": "discrete", "choices": [True]}
    constraint = {"metric": "participation_rate", "operator": ">=", "threshold": 0.5}
    parse_spec(_spec_payload([lever], [constraint] * MAX_CONSTRAINTS))
    with pytest.raises(OptimizerSpecError, match=f"at most {MAX_CONSTRAINTS} items"):
        parse_spec(_spec_payload([lever], [constraint] * (MAX_CONSTRAINTS + 1)))


@pytest.mark.parametrize(
    "text",
    [
        # Alias expansion ("billion laughs" shape).
        "a: &a [x, x, x]\nb: &b [*a, *a, *a]\nc: [*b, *b, *b]\n",
        # An anchor alone is refused too.
        "design_space: &ds {levers: []}\n",
    ],
)
def test_yaml_anchors_and_aliases_are_rejected(tmp_path: Path, text: str) -> None:
    path = tmp_path / "anchors.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(OptimizerSpecError, match="anchors or aliases"):
        load_spec(path)


def test_invalid_yaml_message_names_the_file(tmp_path: Path) -> None:
    path = tmp_path / "broken.yaml"
    path.write_text("design_space: [\n", encoding="utf-8")
    with pytest.raises(OptimizerSpecError, match="invalid YAML in optimizer spec"):
        load_spec(path)


DEEP_YAML = {
    "flow_sequence": "[" * 1500 + "]" * 1500,
    "flow_mapping": "{a: " * 700 + "1" + "}" * 700,
    "block_sequence": "- " * 1500 + "x",
    "mixed_flow": "[{a: " * 600 + "1" + "}]" * 600,
}


@pytest.mark.parametrize("name", sorted(DEEP_YAML))
def test_deeply_nested_yaml_is_a_spec_error(tmp_path: Path, name: str) -> None:
    import time

    path = tmp_path / "deep.yaml"
    path.write_text(DEEP_YAML[name], encoding="utf-8")
    started = time.perf_counter()
    with pytest.raises(OptimizerSpecError, match="nested more than"):
        load_spec(path)
    assert time.perf_counter() - started < 10.0


def test_nesting_at_the_limit_still_parses_as_yaml() -> None:
    from planalign_optimizer.spec_io import MAX_YAML_DEPTH, parse_spec

    nested = "a: " + "[" * (MAX_YAML_DEPTH - 1) + "]" * (MAX_YAML_DEPTH - 1)
    # Valid YAML within the depth limit reaches model validation.
    with pytest.raises(OptimizerSpecError, match="invalid optimizer spec"):
        parse_spec(nested)
