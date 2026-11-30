"""The requirements files CI installs must list what pyproject.toml declares."""

from pathlib import Path
import tomllib

from packaging.requirements import Requirement
import pytest

ROOT = Path(__file__).resolve().parents[2]


def _normalized(specs: list[str]) -> set[str]:
    return {str(Requirement(spec)) for spec in specs}


def _requirements_file(name: str) -> list[str]:
    lines = (ROOT / name).read_text().splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]


def _pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]


@pytest.mark.fast
@pytest.mark.parametrize(
    ("requirements_file", "declared"),
    [
        ("requirements.txt", _pyproject()["dependencies"]),
        ("requirements-dev.txt", _pyproject()["optional-dependencies"]["dev"]),
    ],
)
def test_requirements_file_matches_pyproject(
    requirements_file: str, declared: list[str]
) -> None:
    listed = _normalized(_requirements_file(requirements_file))
    expected = _normalized(declared)
    assert listed == expected, (
        f"{requirements_file} and pyproject.toml differ: "
        f"only in pyproject.toml {sorted(expected - listed)}, "
        f"only in {requirements_file} {sorted(listed - expected)}"
    )
