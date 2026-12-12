"""Tests for effective configuration diffing and provenance."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from _version import __version__
from planalign_api.services import config_diff_service as config_diff_module
from planalign_api.services.config_diff_service import ConfigDiffService
from planalign_api.services.database_path_resolver import ResolvedDatabasePath
from tests.fixtures.scenario_diff import create_scenario_database


def _service(configs: dict[str, dict], paths: dict[str, object] | None = None):
    storage = MagicMock()
    storage.get_merged_config.side_effect = lambda _, scenario_id: configs[scenario_id]
    resolver = MagicMock()
    resolver.resolve.side_effect = lambda _, scenario_id: ResolvedDatabasePath(
        path=paths.get(scenario_id) if paths else None,
        source="scenario" if paths else None,
    )
    return ConfigDiffService(storage, resolver)


def test_deep_diff_is_sorted_atomic_and_cosmetic_free() -> None:
    configs = {
        "a": {
            "name": "A",
            "simulation": {"name": "A", "growth": 0.03, "seed": 1},
            "tiers": [{"rate": 0.5}],
            "only_a": True,
        },
        "b": {
            "name": "B",
            "simulation": {"name": "B", "growth": 0.05, "seed": 1},
            "tiers": [{"rate": 1.0}],
            "only_b": True,
        },
    }
    result = _service(configs).compare("ws", "a", "b", {"a": "A", "b": "B"})
    paths = [item.path for item in result.differences]
    assert paths == sorted(paths)
    assert "name" not in paths
    assert "simulation.name" not in paths
    assert "tiers" in paths
    assert {item.status for item in result.differences} == {
        "changed",
        "only_a",
        "only_b",
    }
    assert result.unchanged_count == 1


def test_null_and_unrecorded_keys_are_not_differences() -> None:
    """A build that omits a key and one that writes it as null agree: no value."""
    configs = {
        "a": {"core": {"level_value": None, "rate": 0.03}},
        "b": {"core": {"rate": 0.03}},
    }
    result = _service(configs).compare("ws", "a", "b", {"a": "A", "b": "B"})
    assert result.differences == []
    assert result.unchanged_count == 2


def test_empty_list_means_unset_only_where_the_engine_says_so() -> None:
    """Studio saves [] after every minimum wage step or acquisition is removed;
    the engine reads that as none. An emptied schedule elsewhere still differs."""
    configs = {
        "a": {
            "compensation": {"minimum_wage": []},
            "workforce": {"acquisitions": []},
            "dc_plan": {"core_age_schedule": []},
        },
        "b": {"compensation": {}, "workforce": {"acquisitions": None}, "dc_plan": {}},
    }
    result = _service(configs).compare("ws", "a", "b", {"a": "A", "b": "B"})
    assert [(d.path, d.status) for d in result.differences] == [
        ("dc_plan.core_age_schedule", "only_a")
    ]
    assert result.unchanged_count == 2


def test_a_section_only_one_run_has_is_diffed_per_setting() -> None:
    """One-sided sections become leaf rows, so the leaf rules still apply."""
    configs = {
        "a": {
            "workforce": {"acquisitions": []},
            "dc_plan": {"core_enabled": True, "nested": {"rate": 0.5}},
            "empty": {},
        },
        "b": {},
    }
    result = _service(configs).compare("ws", "a", "b", {"a": "A", "b": "B"})
    assert [(d.path, d.status, d.a, d.b) for d in result.differences] == [
        ("dc_plan.core_enabled", "only_a", True, None),
        ("dc_plan.nested.rate", "only_a", 0.5, None),
    ]


def test_settings_that_cannot_change_results_are_hidden_only_when_one_sided() -> None:
    """Housekeeping and separately checked keys one run lacks are not shown;
    the same keys recorded by both runs still show when they differ."""
    configs = {
        "a": {
            "setup": {"census_parquet_path": "/runs/a/census.parquet"},
            "storage": {"keep_runs": 5},
            "advanced": {"log_level": "DEBUG", "engine": "polars"},
            "param_pack": {"pack_id": "p1"},
        },
        "b": {"advanced": {"log_level": "INFO"}},
    }
    result = _service(configs).compare("ws", "a", "b", {"a": "A", "b": "B"})
    assert [(d.path, d.status) for d in result.differences] == [
        ("advanced.engine", "only_a"),
        ("advanced.log_level", "changed"),
        ("param_pack.pack_id", "only_a"),
    ]


def test_identical_effective_configs_have_no_differences() -> None:
    config = {"simulation": {"growth": 0.03}}
    result = _service({"a": config, "b": config}).compare(
        "ws", "a", "b", {"a": "A", "b": "B"}
    )
    assert result.differences == []
    assert result.unchanged_count == 1


def test_provenance_seed_mismatch_and_mixed_generation(tmp_path) -> None:
    now = datetime.now(timezone.utc)
    a_path = create_scenario_database(
        tmp_path,
        "a",
        metadata=[
            {"timestamp": now - timedelta(days=1), "fingerprint": "1" * 64, "seed": 7},
            {"timestamp": now, "fingerprint": "2" * 64, "seed": 7},
        ],
    )
    b_path = create_scenario_database(
        tmp_path,
        "b",
        metadata=[{"timestamp": now, "fingerprint": "3" * 64, "seed": 8}],
    )
    configs = {
        "a": {"simulation": {"random_seed": 7}},
        "b": {"simulation": {"random_seed": 8}},
    }
    result = _service(configs, {"a": a_path, "b": b_path}).compare(
        "ws", "a", "b", {"a": "A", "b": "B"}
    )
    assert result.seeds_match is False
    assert result.provenance["a"].config_fingerprint == "2" * 12
    assert "mixed_generation" in result.provenance["a"].drift_reasons
    assert result.drift_warning is True


def test_null_simulation_section_does_not_crash(tmp_path) -> None:
    """config_overrides is a loosely-typed Dict[str, Any]; a scenario whose
    merged config has simulation: null (e.g. an override that nulled out the
    base section) must not raise AttributeError when checking the current
    seed against a stored run's seed."""
    now = datetime.now(timezone.utc)
    a_path = create_scenario_database(
        tmp_path,
        "a",
        metadata=[{"timestamp": now, "fingerprint": "1" * 64, "seed": 7}],
    )
    configs = {"a": {"simulation": None}, "b": {"simulation": {"random_seed": 1}}}

    result = _service(configs, {"a": a_path}).compare(
        "ws", "a", "b", {"a": "A", "b": "B"}
    )

    assert result.provenance["a"].available is True
    assert result.provenance["a"].drift_reasons == []


def test_missing_metadata_degrades_gracefully(tmp_path) -> None:
    a_path = create_scenario_database(tmp_path, "a")
    b_path = create_scenario_database(tmp_path, "b")
    result = _service({"a": {}, "b": {}}, {"a": a_path, "b": b_path}).compare(
        "ws", "a", "b", {"a": "A", "b": "B"}
    )
    assert result.seeds_match is None
    assert not result.provenance["a"].available


def test_current_config_and_seed_mismatch_reasons(tmp_path, monkeypatch) -> None:
    now = datetime.now(timezone.utc)
    a_path = create_scenario_database(
        tmp_path,
        "a",
        metadata=[
            {
                "timestamp": now,
                "fingerprint": "1" * 64,
                "seed": 7,
                "version": __version__,
            }
        ],
    )
    b_path = create_scenario_database(
        tmp_path,
        "b",
        metadata=[
            {
                "timestamp": now,
                "fingerprint": "2" * 64,
                "seed": 9,
                "version": __version__,
            }
        ],
    )
    monkeypatch.setattr(
        config_diff_module.SimulationConfig,
        "model_validate",
        lambda _: object(),
    )
    monkeypatch.setattr(
        config_diff_module,
        "compute_config_fingerprint",
        lambda _: "f" * 64,
    )
    configs = {
        "a": {"simulation": {"random_seed": 8}},
        "b": {"simulation": {"random_seed": 9}},
    }

    result = _service(configs, {"a": a_path, "b": b_path}).compare(
        "ws", "a", "b", {"a": "A", "b": "B"}
    )

    assert result.provenance["a"].drift_reasons == [
        "current_seed_mismatch",
        "current_config_mismatch",
    ]
    assert result.provenance["b"].drift_reasons == ["current_config_mismatch"]


def test_stale_app_version_suppresses_config_mismatch_false_positive(
    tmp_path, monkeypatch
) -> None:
    """get_merged_config injects backward-compat defaults (employer_match,
    employer_core_contribution) that didn't exist when older scenarios ran,
    which would otherwise always fingerprint as "changed" with no real edit.
    A fingerprint mismatch against a run stamped under an older app version
    must not be reported as current_config_mismatch."""
    now = datetime.now(timezone.utc)
    a_path = create_scenario_database(
        tmp_path,
        "a",
        metadata=[
            {
                "timestamp": now,
                "fingerprint": "1" * 64,
                "seed": 7,
                "version": "0.0.1-legacy",
            }
        ],
    )
    monkeypatch.setattr(
        config_diff_module.SimulationConfig, "model_validate", lambda _: object()
    )
    monkeypatch.setattr(
        config_diff_module, "compute_config_fingerprint", lambda _: "f" * 64
    )
    configs = {"a": {"simulation": {"random_seed": 7}}, "b": {}}

    result = _service(configs, {"a": a_path}).compare(
        "ws", "a", "b", {"a": "A", "b": "B"}
    )

    assert result.provenance["a"].drift_reasons == []
    assert result.provenance["a"].drift_warning is False


def test_full_reset_and_calibration_suppress_mixed_generation(tmp_path) -> None:
    now = datetime.now(timezone.utc)
    paths = {}
    for scenario_id, latest in (
        ("a", {"fingerprint": "2" * 64, "full_reset": True}),
        ("b", {"fingerprint": "3" * 64, "run_type": "calibration"}),
    ):
        paths[scenario_id] = create_scenario_database(
            tmp_path,
            scenario_id,
            metadata=[
                {"timestamp": now - timedelta(days=1), "fingerprint": "1" * 64},
                {"timestamp": now, **latest},
            ],
        )
    result = _service({"a": {}, "b": {}}, paths).compare(
        "ws", "a", "b", {"a": "A", "b": "B"}
    )
    assert "mixed_generation" not in result.provenance["a"].drift_reasons
    assert "mixed_generation" not in result.provenance["b"].drift_reasons


def test_provenance_read_does_not_modify_database(tmp_path) -> None:
    now = datetime.now(timezone.utc)
    paths = {
        scenario_id: create_scenario_database(
            tmp_path,
            scenario_id,
            metadata=[{"timestamp": now, "seed": 42}],
        )
        for scenario_id in ("a", "b")
    }
    before = {
        key: (path.stat().st_size, path.stat().st_mtime_ns)
        for key, path in paths.items()
    }

    _service({"a": {}, "b": {}}, paths).compare("ws", "a", "b", {"a": "A", "b": "B"})

    after = {
        key: (path.stat().st_size, path.stat().st_mtime_ns)
        for key, path in paths.items()
    }
    assert after == before


@pytest.mark.fast
def test_binary_noise_is_not_a_difference_but_real_changes_are() -> None:
    """Apply once stored 0.035 * 100 = 3.5000000000000004; newer applies store 3.5."""
    noisy = {
        "compensation": {"target_compensation_growth_percent": 0.035 * 100},
        "tiers": [{"rate": 0.1 + 0.2}],
        "simulation": {"random_seed": 1234567890},
    }
    clean = {
        "compensation": {"target_compensation_growth_percent": 3.5},
        "tiers": [{"rate": 0.3}],
        "simulation": {"random_seed": 1234567890},
    }
    assert config_diff_module.diff_configs(noisy, clean)[0] == []

    changed = {
        "compensation": {"target_compensation_growth_percent": 3.5001},
        "tiers": [{"rate": 0.3000001}],
        "simulation": {"random_seed": 1234567891},
    }
    paths = [item.path for item in config_diff_module.diff_configs(clean, changed)[0]]
    assert paths == [
        "compensation.target_compensation_growth_percent",
        "simulation.random_seed",
        "tiers",
    ]


@pytest.mark.fast
@pytest.mark.parametrize(
    ("section_key", "dc_key"),
    [
        ("employer_core_contribution", "core_hired_on_or_after"),
        ("employer_match", "match_hired_on_or_after"),
    ],
)
@pytest.mark.parametrize("clear_value", [None, "", "   "])
def test_hire_date_cutoff_agrees_across_archive_diff_and_evidence_pack(
    section_key: str, dc_key: str, clear_value
) -> None:
    """Effective hire-date limits fold to one line across archive, diff, and evidence pack (#1427)."""
    from planalign_api.services.config_diff_service import shown_differences
    from planalign_api.services.setting_mirrors import fold_mirrored
    from planalign_api.services.simulation.run_archiver import _effective_config

    studio_inherited = {"dc_plan": {dc_key: "2013-01-01"}}
    studio_cleared = {
        section_key: {"eligibility": {"hired_on_or_after": "2013-01-01"}},
        "dc_plan": {dc_key: clear_value},
    }
    studio_changed = {
        section_key: {"eligibility": {"hired_on_or_after": "2013-01-01"}},
        "dc_plan": {dc_key: "2018-01-01"},
    }
    engine_inherited = {
        section_key: {"eligibility": {"hired_on_or_after": "2013-01-01"}},
        "dc_plan": {},
    }
    omitted = {"dc_plan": {}}

    # 1. Studio inherit vs clear: one folded difference ("2013-01-01" vs None)
    archived_inherit = _effective_config(studio_inherited)
    archived_clear = _effective_config(studio_cleared)
    deltas_clear = config_diff_module.diff_configs(archived_inherit, archived_clear)[0]
    folded_clear = fold_mirrored(shown_differences(deltas_clear))
    assert [(d.path, d.a, d.b, d.status) for d in folded_clear] == [
        (f"dc_plan.{dc_key}", "2013-01-01", None, "only_a")
    ]

    # 2. Studio inherit vs change: one folded difference ("2013-01-01" vs "2018-01-01")
    archived_change = _effective_config(studio_changed)
    deltas_change = config_diff_module.diff_configs(archived_inherit, archived_change)[
        0
    ]
    folded_change = fold_mirrored(shown_differences(deltas_change))
    assert [(d.path, d.a, d.b, d.status) for d in folded_change] == [
        (f"dc_plan.{dc_key}", "2013-01-01", "2018-01-01", "changed")
    ]

    # 3. Engine-key inherit vs Studio clear: one difference on engine path
    archived_engine = _effective_config(engine_inherited)
    deltas_engine_clear = config_diff_module.diff_configs(
        archived_engine, archived_clear
    )[0]
    folded_engine_clear = fold_mirrored(shown_differences(deltas_engine_clear))
    assert [(d.path, d.a, d.b, d.status) for d in folded_engine_clear] == [
        (f"{section_key}.eligibility.hired_on_or_after", "2013-01-01", None, "only_a")
    ]

    # 4. Omitted vs Studio clear: zero differences (exact parity)
    assert (
        config_diff_module.diff_configs(_effective_config(omitted), archived_clear)[0]
        == []
    )

    # 5. Unrun ConfigDiffService.compare matches archived diff for inherit vs clear
    unrun = _service({"a": engine_inherited, "b": studio_cleared}).compare(
        "ws", "a", "b", {"a": "A", "b": "B"}
    )
    assert [(d.path, d.a, d.b, d.status) for d in fold_mirrored(unrun.differences)] == [
        (f"{section_key}.eligibility.hired_on_or_after", "2013-01-01", None, "only_a")
    ]


def test_engine_key_against_studio_override_is_one_difference() -> None:
    """A inherits the engine key, B overrides it in dc_plan: one row, not two."""
    normalize = config_diff_module._normalize_hire_date_cutoffs
    path = "employer_core_contribution.eligibility.hired_on_or_after"
    inherited = {
        "employer_core_contribution": {
            "eligibility": {"hired_on_or_after": "2013-01-01"}
        }
    }
    overridden = {**inherited, "dc_plan": {"core_hired_on_or_after": "2018-01-01"}}

    deltas = config_diff_module.diff_configs(
        normalize(inherited, "a"), normalize(overridden, "b")
    )[0]

    assert [(d.path, d.a, d.b, d.status) for d in deltas] == [
        (path, "2013-01-01", "2018-01-01", "changed")
    ]
    assert overridden["dc_plan"] == {"core_hired_on_or_after": "2018-01-01"}
