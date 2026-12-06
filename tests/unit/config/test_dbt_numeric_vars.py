"""Numeric dbt vars are type-checked in Python and again where SQL uses them."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable

import jinja2
import pytest

from planalign_orchestrator.config.dbt_var_validation import validate_dbt_vars

pytestmark = pytest.mark.fast

DBT_ROOT = Path(__file__).resolve().parents[3] / "dbt"
NUMBER_VAR = re.compile(r"number_var\('([a-z_]+)'")


class _Return(Exception):
    def __init__(self, value: Any) -> None:
        self.value = value


class _CompileError(Exception):
    pass


def _raise_return(value: Any) -> None:
    raise _Return(value)


def _raise_compile_error(message: str) -> None:
    raise _CompileError(message)


def _macros(variables: dict[str, Any]) -> Any:
    """Load the macros with dbt's ``return``, ``var`` and ``exceptions``."""
    env = jinja2.Environment()
    env.globals.update(
        {
            "return": _raise_return,
            "var": lambda name, default=None: variables.get(name, default),
            "exceptions": type(
                "Exceptions",
                (),
                {"raise_compiler_error": staticmethod(_raise_compile_error)},
            ),
        }
    )
    utils = DBT_ROOT / "macros" / "utils"
    numbers = env.from_string((utils / "require_number.sql").read_text()).module
    # dbt calls each macro through a wrapper that catches its return().
    env.globals["require_number"] = lambda *a, **k: _call(
        numbers.require_number, *a, **k
    )
    seeds = env.from_string((utils / "subsystem_seed.sql").read_text()).module
    return type(
        "Macros",
        (),
        {"number_var": numbers.number_var, "subsystem_seed": seeds.subsystem_seed},
    )


def _call(macro: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return macro(*args, **kwargs)
    except _Return as result:
        return result.value


@pytest.mark.parametrize("value", [0, 0.035, 1, 500000])
def test_number_var_returns_the_value_unchanged(value: float) -> None:
    module = _macros({"merit_budget": value})
    result = _call(module.number_var, "merit_budget", 0.035)
    assert result == value and type(result) is type(value)


@pytest.mark.parametrize("value", ["0.03", True, None, [1]])
def test_number_var_stops_the_compile_for_other_values(value: object) -> None:
    module = _macros({"merit_budget": value})
    with pytest.raises(_CompileError, match="merit_budget must be a number"):
        _call(module.number_var, "merit_budget", 0.035)


def test_number_var_allows_none_when_asked() -> None:
    module = _macros({})
    result = _call(
        module.number_var, "voluntary_enrollment_rate", None, allow_none=True
    )
    assert result is None


def test_subsystem_seed_renders_the_integer_seed() -> None:
    assert _call(_macros({"random_seed_hiring": 777}).subsystem_seed, "hiring") == "777"
    assert _call(_macros({"random_seed": 42}).subsystem_seed, "promotion") == "42"


@pytest.mark.parametrize("value", ["42", 4.2, True])
def test_subsystem_seed_requires_an_integer(value: object) -> None:
    with pytest.raises(_CompileError, match="must be an integer"):
        _call(_macros({"random_seed_hiring": value}).subsystem_seed, "hiring")


def _number_var_names() -> list[str]:
    names = {
        name
        for folder in ("models", "macros")
        for path in (DBT_ROOT / folder).rglob("*.sql")
        for name in NUMBER_VAR.findall(path.read_text())
    }
    return sorted(names)


def test_number_var_is_used_for_known_sites() -> None:
    names = _number_var_names()
    for expected in ("merit_budget", "cola_rate", "promotion_max_cap_amount"):
        assert expected in names


@pytest.mark.parametrize("name", _number_var_names())
def test_every_number_var_is_type_checked_in_python(name: str) -> None:
    assert validate_dbt_vars({name: "0.1 OR 1=1"}), name


@pytest.mark.parametrize(
    "name",
    [
        "raise_budget",
        "plan_eligibility_minimum_age",
        "random_seed_hiring",
        "random_seed",
    ],
)
def test_other_numeric_vars_reject_text(name: str) -> None:
    assert validate_dbt_vars({name: "1"}), name
