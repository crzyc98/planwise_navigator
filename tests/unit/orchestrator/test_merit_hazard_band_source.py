"""Merit hazard rows use the band labels that employees are banded with.

Merit events inner-join employees to `int_hazard_merit` on band labels. The
labels employees get come from the band seeds, so the hazard table must read
the same seeds. Reading them from another table's rows drops every employee
in a renamed band (#1410).
"""

from __future__ import annotations

import pytest

from tests.helpers.dbt_manifest import load_production_manifest, model_nodes

pytestmark = pytest.mark.fast

BAND_SEEDS = {"config_age_bands", "config_tenure_bands"}


def test_merit_hazard_reads_band_labels_from_the_band_seeds() -> None:
    manifest = load_production_manifest()
    reads = {
        dependency.split(".")[-1]
        for dependency in model_nodes(manifest)["int_hazard_merit"]["depends_on"][
            "nodes"
        ]
    }
    assert BAND_SEEDS <= reads
    assert not {name for name in reads if "termination_hazard" in name}
