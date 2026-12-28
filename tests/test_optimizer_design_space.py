"""Optimizer design-space tests."""

import pytest

from planalign_optimizer.design_space import candidate_identity, sample_candidates
from planalign_optimizer.models import DesignSpaceSpec, LeverSpec

pytestmark = pytest.mark.fast


def test_sampler_stays_inside_mixed_domains() -> None:
    space = DesignSpaceSpec(
        levers=(
            LeverSpec(
                name="auto_enrollment.default_deferral_rate",
                kind="continuous",
                bounds=(0.03, 0.08),
            ),
            LeverSpec(
                name="auto_enrollment.scope",
                kind="discrete",
                choices=("new_hires_only", "all_eligible_employees"),
            ),
        )
    )
    values = sample_candidates(space, 12, seed=42)
    assert 1 <= len(values) <= 12
    assert all(0.03 <= item[space.levers[0].name] <= 0.08 for item in values)
    assert all(item[space.levers[1].name] in space.levers[1].choices for item in values)


def test_zero_and_one_lever_spaces_are_valid() -> None:
    assert sample_candidates(DesignSpaceSpec(), 5, seed=1) == [{}]
    one = DesignSpaceSpec(
        levers=(
            LeverSpec(
                name="auto_enrollment.scope", kind="discrete", choices=("a", "b")
            ),
        )
    )
    assert sample_candidates(one, 5, seed=1) == [
        {"auto_enrollment.scope": "a"},
        {"auto_enrollment.scope": "b"},
    ]


def test_candidate_identity_is_exact_not_tolerant() -> None:
    first = {"x": 0.1}
    assert candidate_identity(first) == candidate_identity(dict(first))
    assert candidate_identity(first) != candidate_identity({"x": 0.10000000000000002})


def test_truncated_discrete_grid_still_varies_every_lever() -> None:
    """A budget smaller than the full grid must not pin early levers to one choice.

    ``itertools.product`` varies its last domain fastest, so lexicographically
    truncating it (the pre-fix behavior) would leave the first lever fixed at
    its first choice across every sampled candidate. The seeded, spread
    sample must not have that property.
    """
    space = DesignSpaceSpec(
        levers=(
            LeverSpec(name="a", kind="discrete", choices=("a1", "a2", "a3", "a4")),
            LeverSpec(name="b", kind="discrete", choices=("b1", "b2", "b3", "b4")),
        )
    )
    values = sample_candidates(space, 6, seed=7)
    assert len(values) == 6
    assert len({item["a"] for item in values}) > 1
    assert len({item["b"] for item in values}) > 1


def test_discrete_grid_is_deterministic_under_the_same_seed() -> None:
    space = DesignSpaceSpec(
        levers=(LeverSpec(name="a", kind="discrete", choices=("a1", "a2", "a3", "a4")),)
    )
    assert sample_candidates(space, 2, seed=3) == sample_candidates(space, 2, seed=3)


def test_full_grid_is_exhausted_when_budget_covers_it() -> None:
    space = DesignSpaceSpec(
        levers=(LeverSpec(name="a", kind="discrete", choices=("a1", "a2", "a3")),)
    )
    values = sample_candidates(space, 50, seed=1)
    assert {item["a"] for item in values} == {"a1", "a2", "a3"}
    assert len(values) == 3


def _old_discrete_grid(
    levers: tuple[LeverSpec, ...], candidate_count: int, *, seed: int
) -> list[dict[str, object]]:
    """The pre-#1353 implementation, kept verbatim as the equivalence oracle."""
    import itertools
    import random

    domains = [lever.choices or () for lever in levers]
    full = list(itertools.product(*domains))
    if len(full) <= candidate_count:
        points = full
    else:
        rng = random.Random(seed)
        indices = sorted(rng.sample(range(len(full)), candidate_count))
        points = [full[index] for index in indices]
    return [
        {lever.name: value for lever, value in zip(levers, point, strict=True)}
        for point in points
    ]


def _discrete_space(*choice_sets: tuple[object, ...]) -> DesignSpaceSpec:
    return DesignSpaceSpec(
        levers=tuple(
            LeverSpec(name=f"lever_{index}", kind="discrete", choices=choices)
            for index, choices in enumerate(choice_sets)
        )
    )


EQUIVALENCE_SPACES = [
    _discrete_space(("a", "b", "c")),
    _discrete_space((1, 2), (0.1, 0.2, 0.3)),
    _discrete_space((True, False), ("x", "y", "z", "w"), (1, 2, 3, 4, 5)),
    _discrete_space(tuple(range(7)), tuple(range(11)), tuple(range(3))),
    _discrete_space(*[tuple(range(4))] * 6),
    _discrete_space(tuple(range(100)), tuple(range(100))),
    # Repeated choices are legal and must decode to the same duplicates.
    _discrete_space(("a", "a", "b"), (0, 1)),
]


@pytest.mark.parametrize("space", EQUIVALENCE_SPACES)
@pytest.mark.parametrize("budget", [1, 2, 5, 17, 60, 4096, 20000])
@pytest.mark.parametrize("seed", [0, 1, 42, 1353])
def test_discrete_sampling_matches_previous_implementation(
    space: DesignSpaceSpec, budget: int, seed: int
) -> None:
    expected = _old_discrete_grid(space.levers, budget, seed=seed)
    assert sample_candidates(space, budget, seed=seed) == expected


def test_discrete_sampling_never_enumerates_the_grid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import itertools
    import time

    def _no_product(*args: object) -> object:
        raise AssertionError("the discrete grid must not be enumerated")

    monkeypatch.setattr(itertools, "product", _no_product)
    # 100**8 = 1e16 points: far beyond what a list could ever hold.
    space = _discrete_space(*[tuple(range(100))] * 8)
    started = time.perf_counter()
    first = sample_candidates(space, 120, seed=7)
    elapsed = time.perf_counter() - started
    assert len(first) == 120
    assert len({candidate_identity(values) for values in first}) == 120
    assert first == sample_candidates(space, 120, seed=7)
    assert elapsed < 10.0
