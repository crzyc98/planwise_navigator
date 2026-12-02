"""Calibration's base-table check covers every relation its dbt build reads as-is.

A calibration database is copied from a completed run (possibly from an
archive) and the comp-only build reads some of its relations without
rebuilding them. Those must be base tables, so the list the runtime check uses
is compared against the dbt manifest here.
"""

from __future__ import annotations

from typing import Any

from planalign_orchestrator.calibration_runner import CALIBRATION_DBT_INPUTS
from planalign_orchestrator.pipeline.workflow import WorkflowBuilder
from tests.helpers.dbt_manifest import load_production_manifest, model_nodes

START_YEAR = 2025


def _selected(models: dict[str, dict[str, Any]], year: int) -> set[str]:
    selected: set[str] = set()
    for stage in WorkflowBuilder.build_calibration_year_workflow(year, START_YEAR):
        for name in stage.models:
            if name.endswith(".*"):
                package = name[:-2]
                selected |= {m for m, node in models.items() if package in node["fqn"]}
            else:
                selected.add(name)
    return selected


def _reads(year: int) -> tuple[set[str], set[str]]:
    """(relations the year's build reads but doesn't select, its selection)."""
    manifest = load_production_manifest(year)
    nodes = {**manifest["nodes"], **manifest.get("sources", {})}
    models = model_nodes(manifest)
    selected = _selected(models, year)
    reads: set[str] = set()

    def visit(node: dict[str, Any]) -> None:
        for dependency_id in node["depends_on"]["nodes"]:
            dependency = nodes.get(dependency_id)
            if dependency is None:
                continue
            kind = dependency["resource_type"]
            if kind == "model" and dependency["config"]["materialized"] == "ephemeral":
                visit(dependency)  # inlined: its own refs are read directly
            elif kind == "source":
                reads.add(dependency.get("identifier") or dependency["name"])
            elif dependency["name"] not in selected:
                reads.add(dependency["name"])

    for name in selected:
        if name in models:
            visit(models[name])
    return reads, selected


def test_dbt_inputs_match_what_the_calibration_build_reads_as_is() -> None:
    # Calibration always builds the start year first, so a later year reads as
    # is only what the start year did not already rebuild.
    first_reads, first_selected = _reads(START_YEAR)
    later_reads, _ = _reads(START_YEAR + 1)
    as_is = first_reads | (later_reads - first_selected)
    assert as_is == set(CALIBRATION_DBT_INPUTS)
