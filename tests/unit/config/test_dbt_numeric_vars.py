"""Numeric dbt vars are type-checked in Python and again where SQL uses them."""

from __future__ import annotations

import math
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import jinja2
import pytest

from planalign_orchestrator.config.dbt_var_validation import validate_dbt_vars

pytestmark = pytest.mark.fast

DBT_ROOT = Path(__file__).resolve().parents[3] / "dbt"
CHECKED_VAR = re.compile(r"require_number\(var\('([a-z_]+)'")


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
            "exceptions": SimpleNamespace(raise_compiler_error=_raise_compile_error),
            "modules": SimpleNamespace(re=re),
        }
    )
    utils = DBT_ROOT / "macros" / "utils"
    numbers = env.from_string((utils / "require_number.sql").read_text()).module
    seeds = env.from_string((utils / "subsystem_seed.sql").read_text()).module
    return SimpleNamespace(
        require_number=numbers.require_number, subsystem_seed=seeds.subsystem_seed
    )


def _call(macro: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return macro(*args, **kwargs)
    except _Return as result:
        return result.value


@pytest.mark.parametrize("value", [0, 0.035, 1, 500000])
def test_require_number_returns_the_value_unchanged(value: float) -> None:
    result = _call(_macros({}).require_number, value, "merit_budget")
    assert result == value and type(result) is type(value)


@pytest.mark.parametrize(
    "value",
    [
        "0.03",
        "1e-05x",
        "e-05",
        "1.0e",
        "+1e-05",
        True,
        None,
        [1],
        math.nan,
        math.inf,
        -math.inf,
        "1e999",
        "-1e999",
    ],
)
def test_require_number_stops_the_compile_for_other_values(value: object) -> None:
    with pytest.raises(_CompileError, match="merit_budget must be a finite number"):
        _call(_macros({}).require_number, value, "merit_budget")


@pytest.mark.parametrize(
    "value", ["1e-05", "5e-05", "-1e-06", "1E+16", "1.5e+17", "2.e-7"]
)
def test_require_number_returns_exponent_text_unchanged(value: str) -> None:
    """dbt reads --vars as YAML 1.1, which keeps 1e-05 as text."""
    assert _call(_macros({}).require_number, value, "cola_rate") == value


def test_require_number_allows_none_when_asked() -> None:
    result = _call(_macros({}).require_number, None, "rate", allow_none=True)
    assert result is None


def test_subsystem_seed_renders_the_integer_seed() -> None:
    assert _call(_macros({"random_seed_hiring": 777}).subsystem_seed, "hiring") == "777"
    assert _call(_macros({"random_seed": 42}).subsystem_seed, "promotion") == "42"


@pytest.mark.parametrize("value", ["42", 4.2, True])
def test_subsystem_seed_requires_an_integer(value: object) -> None:
    with pytest.raises(_CompileError, match="must be an integer"):
        _call(_macros({"random_seed_hiring": value}).subsystem_seed, "hiring")


def _checked_var_names() -> list[str]:
    names = {
        name
        for folder in ("models", "macros")
        for path in (DBT_ROOT / folder).rglob("*.sql")
        for name in CHECKED_VAR.findall(path.read_text())
    }
    return sorted(names)


def test_require_number_is_used_for_known_sites() -> None:
    names = _checked_var_names()
    for expected in ("merit_budget", "cola_rate", "promotion_max_cap_amount"):
        assert expected in names


@pytest.mark.parametrize("name", _checked_var_names())
def test_every_checked_var_is_type_checked_in_python(name: str) -> None:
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


@pytest.mark.parametrize(
    "variables",
    [{"cola_rate": 10**400}, {"promotion_max_cap_amount": 10**400}],
)
def test_ints_beyond_the_float_range_are_rejected(variables: dict[str, Any]) -> None:
    assert validate_dbt_vars(variables)
