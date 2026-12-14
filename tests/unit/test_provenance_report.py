import hashlib
from pathlib import Path

import pytest

from planalign_api.services.provenance.locator import (
    IdentityConflictError,
    RunNotFoundError,
)
from planalign_api.services.provenance.render import (
    canonical_payload,
    render_json,
    render_markdown,
)
from planalign_api.services.provenance.report import build_provenance_report
from tests.fixtures.run_provenance import RUN_ID, build_archive
from planalign_api.services.provenance.capture import ProvenanceRecorder
from planalign_api.models.provenance import EvidenceFinding

pytestmark = pytest.mark.fast


@pytest.mark.parametrize("capture_finding", [False, True])
def test_partial_dirty_source_is_unverifiable_and_archive_unchanged(
    tmp_path: Path,
    capture_finding: bool,
):
    run_dir = build_archive(tmp_path)
    recorder = ProvenanceRecorder(run_dir)
    manifest = recorder.read()
    original_sha = manifest.software.git_commit_sha
    manifest.software.working_tree_state = "dirty"
    manifest.software.working_tree_fingerprint = None
    specific_reason = "nested repository content cannot be bound; use a clean checkout"
    if capture_finding:
        manifest.capture_findings.append(
            EvidenceFinding(
                field_path="evidence.software.working_tree_fingerprint",
                code="unavailable",
                reason=specific_reason,
                required=True,
            )
        )
    recorder.write(manifest)
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in run_dir.iterdir()}
    report = build_provenance_report(tmp_path, RUN_ID)
    assert report.evidence.software.git_commit_sha == original_sha
    assert report.evidence.software.working_tree_state == "dirty"
    assert report.verification_disposition == "unverifiable"
    assert any(
        item.field_path == "evidence.software.working_tree_fingerprint"
        and (not capture_finding or item.reason == specific_reason)
        for item in report.missing_evidence
    )
    assert before == {
        p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in run_dir.iterdir()
    }


def test_complete_archive_is_fully_verified_and_unchanged(tmp_path: Path):
    run_dir = build_archive(tmp_path)
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in run_dir.iterdir()}
    report = build_provenance_report(tmp_path, RUN_ID)
    assert report.verification_disposition == "fully_verified"
    assert report.evidence.event_counts[0].count == 0
    assert hashlib.sha256(canonical_payload(report)).hexdigest() == report.digest.value
    assert report.digest.value in render_json(report)
    assert report.digest.value in render_markdown(report)
    assert before == {
        p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in run_dir.iterdir()
    }


def test_legacy_archive_is_unverifiable_without_current_fallback(tmp_path: Path):
    build_archive(tmp_path, legacy=True)
    report = build_provenance_report(tmp_path, RUN_ID)
    assert report.verification_disposition == "unverifiable"
    assert report.evidence.software.git_commit_sha is None
    assert report.evidence.configuration.fingerprint is None
    assert report.missing_evidence


def test_unknown_and_duplicate_run_ids_are_strict(tmp_path: Path):
    with pytest.raises(RunNotFoundError):
        build_provenance_report(tmp_path, RUN_ID)
    build_archive(tmp_path / "one")
    build_archive(tmp_path / "two")
    with pytest.raises(IdentityConflictError):
        build_provenance_report(tmp_path, RUN_ID)


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_failed_or_cancelled_archive_is_incomplete_not_verified(
    tmp_path: Path, status: str
):
    build_archive(tmp_path, status=status)
    report = build_provenance_report(tmp_path, RUN_ID)
    assert report.evidence.run.status == status
    assert report.verification_disposition == "incomplete"


def test_malformed_manifest_is_unverifiable(tmp_path: Path):
    run_dir = build_archive(tmp_path)
    (run_dir / "provenance.json").write_text("{malformed", encoding="utf-8")
    report = build_provenance_report(tmp_path, RUN_ID)
    assert report.verification_disposition == "unverifiable"
    assert any(
        item.field_path == "provenance_manifest" for item in report.missing_evidence
    )


def test_archived_configuration_tamper_is_reported(tmp_path: Path):
    run_dir = build_archive(tmp_path)
    original = build_provenance_report(tmp_path, RUN_ID)
    (run_dir / "config.yaml").write_text(
        "simulation:\n  start_year: 2025\n  end_year: 2025\n  random_seed: 999\nplan_design_id: plan-a\n",
        encoding="utf-8",
    )
    tampered = build_provenance_report(tmp_path, RUN_ID)
    assert tampered.verification_disposition == "unverifiable"
    assert tampered.digest.value != original.digest.value
    assert any(item.code == "integrity_mismatch" for item in tampered.missing_evidence)


def test_engine_event_types_are_supported(tmp_path: Path):
    run_dir = build_archive(tmp_path)
    manifest_path = run_dir / "provenance.json"
    payload = manifest_path.read_text(encoding="utf-8")
    payload = payload.replace('"event_type": "TOTAL"', '"event_type": "RAISE"')
    manifest_path.write_text(payload, encoding="utf-8")
    report = build_provenance_report(tmp_path, RUN_ID)
    assert not any(
        finding.field_path.endswith("event_type") for finding in report.missing_evidence
    )


def test_archive_normalization_and_match_response_event_are_not_integrity_failures(
    tmp_path: Path,
):
    run_dir = build_archive(tmp_path)
    manifest_path = run_dir / "provenance.json"
    payload = manifest_path.read_text(encoding="utf-8").replace(
        '"event_type": "TOTAL"', '"event_type": "deferral_match_response"'
    )
    manifest_path.write_text(payload, encoding="utf-8")
    config_path = run_dir / "config.yaml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "compensation:\n  cola_rate: 0.02\n",
        encoding="utf-8",
    )

    report = build_provenance_report(tmp_path, RUN_ID)

    assert report.verification_disposition == "fully_verified"
    assert not any(
        finding.code == "integrity_mismatch"
        or finding.field_path.endswith("event_type")
        for finding in report.missing_evidence
    )


def test_single_design_provenance_report_omits_plan_designs_and_stays_byte_identical(
    tmp_path: Path,
):
    import json

    build_archive(tmp_path)
    report = build_provenance_report(tmp_path, RUN_ID)
    assert report.plan_designs is None
    assert "plan_designs" not in report.evidence.model_dump()

    expected_digest = "6a25b7b7ba3f94e19585c052b1870b1e06f2173825597df77a54dd693b28102f"
    # Compute the origin/main (0d82961b) canonical digest from the four covered fields.
    origin_main_source = {
        "report_schema_version": "1.0",
        "evidence": report.evidence.model_dump(mode="python"),
        "missing_evidence": [],
        "verification_disposition": "fully_verified",
    }
    origin_main_source["evidence"].pop("plan_designs", None)
    assert (
        hashlib.sha256(canonical_payload(origin_main_source)).hexdigest()
        == expected_digest
    )
    assert hashlib.sha256(canonical_payload(report)).hexdigest() == expected_digest
    assert report.digest.value == expected_digest

    expected_json_obj = {
        "report_schema_version": "1.0",
        "evidence": {
            "run": {
                "run_id": RUN_ID,
                "workspace_id": "workspace",
                "scenario_id": "scenario-a",
                "plan_design_id": "plan-a",
                "status": "completed",
                "intended_start_year": 2025,
                "intended_end_year": 2025,
                "completed_years": [2025],
            },
            "timing": {
                "started_at": "2025-01-01T00:00:00Z",
                "completed_at": "2025-01-01T00:01:00Z",
                "duration_seconds": 60.0,
                "terminal_stage": "REPORTING",
                "stage_completions": [],
            },
            "software": {
                "planalign_version": "1.0.0",
                "git_commit_sha": "c" * 40,
                "working_tree_state": "clean",
                "working_tree_fingerprint": None,
            },
            "configuration": {
                "effective": {
                    "simulation": {
                        "start_year": 2025,
                        "end_year": 2025,
                        "random_seed": 7,
                    },
                    "plan_design_id": "plan-a",
                },
                "fingerprint": (
                    "c4208d6c6339890e71c2fcb7bd1ec4594ffbe40c66cd5965b7c2356acb68bba7"
                ),
                "fingerprint_method": "sha256-canonical-effective-config-v1",
                "redactions": [],
            },
            "random_seed": 7,
            "census_input": {
                "logical_name": "census.parquet",
                "sha256": "b" * 64,
                "size_bytes": 100,
                "record_count": 10,
                "format": "parquet",
            },
            "seed_files": [
                {
                    "logical_name": "config.csv",
                    "sha256": "a" * 64,
                    "size_bytes": 20,
                }
            ],
            "event_counts": [
                {"simulation_year": 2025, "event_type": "TOTAL", "count": 0}
            ],
            "workforce_reconciliations": [
                {
                    "simulation_year": 2025,
                    "opening_workforce": 10,
                    "hires": 0,
                    "terminations": 0,
                    "expected_closing_workforce": 10,
                    "actual_closing_workforce": 10,
                    "variance": 0,
                    "opening_source": "baseline",
                }
            ],
            "validation_results": [
                {
                    "simulation_year": 2025,
                    "check_name": "event_sequence_validation",
                    "severity": "error",
                    "passed": True,
                    "affected_record_count": 0,
                }
            ],
            "validation_disposition": "passed",
        },
        "missing_evidence": [],
        "verification_disposition": "fully_verified",
        "digest": {
            "algorithm": "SHA-256",
            "canonicalization": "planalign-provenance-json-v1",
            "value": expected_digest,
        },
        "sign_off": {
            "report_digest": expected_digest,
            "reviewer_name": None,
            "decision": None,
            "timestamp": None,
            "comments": None,
        },
    }
    expected_json = json.dumps(expected_json_obj, indent=2) + "\n"
    assert render_json(report) == expected_json

    expected_markdown = (
        "# PlanAlign Run Provenance Audit Sheet\n\n"
        f"**Run ID:** `{RUN_ID}`\n"
        "**Archived status:** completed\n"
        "**Verification disposition:** **Fully Verified**\n\n"
        "## Missing/Unavailable Evidence\n\n"
        "None\n\n"
        "## Run Identity and Execution Timing\n\n"
        "- Workspace: workspace\n"
        "- Scenario design: scenario-a\n"
        "- Plan design: plan-a\n"
        "- Simulation years: 2025–2025\n"
        "- Completed years: 2025\n"
        "- Started: 2025-01-01 00:00:00+00:00\n"
        "- Completed: 2025-01-01 00:01:00+00:00\n"
        "- Duration seconds: 60.0\n"
        "- Terminal stage: REPORTING\n\n"
        "| Year | Stage | Started | Completed | Seconds | Outcome |\n"
        "|---:|---|---|---|---:|---|\n"
        "| — | — | — | — | — | — |\n\n"
        "## Software and Source State\n\n"
        "- PlanAlign version: 1.0.0\n"
        f"- Git commit SHA: {'c' * 40}\n"
        "- Working tree: clean\n"
        "- Working-tree fingerprint: None\n\n"
        "## Effective Configuration and Fingerprint\n\n"
        "- Fingerprint: `c4208d6c6339890e71c2fcb7bd1ec4594ffbe40c66cd5965b7c2356acb68bba7`\n"
        "- Method: sha256-canonical-effective-config-v1\n"
        "- Redactions: None\n"
        "- Random seed: 7\n\n"
        "```json\n"
        "{\n"
        '  "plan_design_id": "plan-a",\n'
        '  "simulation": {\n'
        '    "end_year": 2025,\n'
        '    "random_seed": 7,\n'
        '    "start_year": 2025\n'
        "  }\n"
        "}\n"
        "```\n\n"
        "## Census Input and Effective Seed Files\n\n"
        "- Census: census.parquet\n"
        f"- Census SHA-256: `{'b' * 64}`\n"
        "- Census records: 10\n"
        "- Census size bytes: 100\n"
        "- Census format: parquet\n\n"
        f"- `config.csv`: `{'a' * 64}` (20 bytes)\n\n"
        "## Event Counts by Simulation Year and Event Type\n\n"
        "| Year | Event type | Count |\n"
        "|---:|---|---:|\n"
        "| 2025 | TOTAL | 0 |\n\n"
        "## Annual Workforce Reconciliation\n\n"
        "| Year | Opening | Hires | Terminations | Expected close | Actual close | Variance | Opening source |\n"
        "|---:|---:|---:|---:|---:|---:|---:|---|\n"
        "| 2025 | 10 | 0 | 0 | 10 | 10 | 0 | baseline |\n\n"
        "## Captured Validation Results\n\n"
        "Overall disposition: **passed**\n\n"
        "| Year | Check | Severity | Outcome | Affected records |\n"
        "|---:|---|---|---|---:|\n"
        "| 2025 | event_sequence_validation | error | PASS | 0 |\n\n"
        "## Integrity Verification\n\n"
        "- Algorithm: SHA-256\n"
        "- Canonicalization: `planalign-provenance-json-v1`\n"
        f"- Report digest: `{expected_digest}`\n\n"
        "Remove `digest` and `sign_off`, canonicalize the four covered report fields "
        "with `planalign-provenance-json-v1`, and compare SHA-256 with the value above.\n\n"
        "## Reviewer Sign-Off\n\n"
        f"Report digest approved: {expected_digest}\n"
        "Reviewer name: ______________________________\n"
        "Decision:      ______________________________\n"
        "Timestamp:     ______________________________\n"
        "Comments:      ______________________________\n"
        "               ______________________________\n"
    )
    assert render_markdown(report) == expected_markdown


def test_grandfathered_provenance_report_describes_each_design_and_verifies(
    tmp_path: Path,
):
    run_dir = build_archive(tmp_path)
    recorder = ProvenanceRecorder(run_dir)
    manifest = recorder.read()
    effective = {
        "simulation": {"start_year": 2025, "end_year": 2025, "random_seed": 7},
        "plan_design_id": "plan-a",
        "dc_plan": {"match_enabled": True, "core_enabled": True},
        "plan_design_assignment": {
            "default_plan_design_id": "existing_employees",
            "rules": [
                {
                    "type": "hire_date_cutoff",
                    "cutoff": "2018-01-01",
                    "plan_design_id": "new_hires",
                }
            ],
        },
        "plan_design_parameters": {
            "existing_employees": {
                "match": {
                    "family": "deferral_based",
                    "cap_percent": 0.04,
                    "tiers": [
                        {"employee_min": 0.0, "employee_max": 0.04, "match_rate": 1.0}
                    ],
                },
                "employer_core": {
                    "family": "flat",
                    "contribution_rate": 0.03,
                    "integration_enabled": False,
                },
            },
            "new_hires": {
                "match": {"family": "none"},
                "employer_core": {"family": "none"},
            },
        },
    }
    manifest.configuration.effective = effective
    recorder.write(manifest)

    report = build_provenance_report(tmp_path, RUN_ID)
    assert report.verification_disposition == "fully_verified"
    assert report.plan_designs is not None
    assert "plan_designs" not in report.evidence.model_dump()
    assert [item.model_dump() for item in report.plan_designs] == [
        {
            "plan_design_id": "existing_employees",
            "cohort": "Hired before 2018-01-01",
            "match": "100% of the first 4% deferred (up to 4% of pay).",
            "core": "3% of pay, whether or not the employee defers.",
        },
        {
            "plan_design_id": "new_hires",
            "cohort": "Hired on or after 2018-01-01",
            "match": "No match.",
            "core": "No core contribution.",
        },
    ]
    # Digest matches origin/main (computed without any plan_designs prose).
    payload_bytes = canonical_payload(report)
    assert b'"plan_designs"' not in payload_bytes
    assert hashlib.sha256(payload_bytes).hexdigest() == report.digest.value
    without_descriptions = report.model_copy(update={"plan_designs": None})
    assert (
        hashlib.sha256(canonical_payload(without_descriptions)).hexdigest()
        == report.digest.value
    )
    # Editing prose wording does not alter the digest.
    reworded = report.model_copy(
        update={
            "plan_designs": [
                report.plan_designs[0].model_copy(
                    update={"match": "Completely reworded match prose."}
                ),
                report.plan_designs[1],
            ]
        }
    )
    assert (
        hashlib.sha256(canonical_payload(reworded)).hexdigest() == report.digest.value
    )

    markdown = render_markdown(report)
    assert "- Assigned plan designs:" in markdown
    assert (
        "  - `existing_employees` (Hired before 2018-01-01) — "
        "Match: 100% of the first 4% deferred (up to 4% of pay). "
        "Core: 3% of pay, whether or not the employee defers."
    ) in markdown
    assert (
        "  - `new_hires` (Hired on or after 2018-01-01) — "
        "Match: No match. Core: No core contribution."
    ) in markdown


def test_grandfathered_provenance_report_respects_run_wide_off_switches(tmp_path: Path):
    run_dir = build_archive(tmp_path)
    recorder = ProvenanceRecorder(run_dir)
    manifest = recorder.read()
    manifest.configuration.effective = {
        "simulation": {"start_year": 2025, "end_year": 2025, "random_seed": 7},
        "plan_design_id": "plan-a",
        "dc_plan": {"core_status": "none", "match_status": "none"},
        "plan_design_assignment": {
            "default_plan_design_id": "existing",
            "rules": [{"cutoff": "2018-01-01", "plan_design_id": "new_hires"}],
        },
        "plan_design_parameters": {
            "existing": {
                "match": {
                    "family": "deferral_based",
                    "cap_percent": 0.04,
                    "tiers": [
                        {"employee_min": 0.0, "employee_max": 0.04, "match_rate": 1.0}
                    ],
                },
                "employer_core": {"family": "flat", "contribution_rate": 0.03},
            },
            "new_hires": {
                "match": {"family": "none"},
                "employer_core": {"family": "flat", "contribution_rate": 0.05},
            },
        },
    }
    recorder.write(manifest)

    report = build_provenance_report(tmp_path, RUN_ID)
    assert report.plan_designs is not None
    for item in report.plan_designs:
        assert item.match == "No match (off for everyone)."
        assert item.core == "No core contribution (off for everyone)."


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize(
    "bad_design_fields",
    [
        {
            "plan_design_assignment": {
                "default_plan_design_id": "existing",
                "rules": [{"cutoff": "2020-01-01", "plan_design_id": "new_hires"}],
            },
            "plan_design_parameters": {
                "existing": {
                    "match": {"family": "deferral_based", "tiers": [None]},
                    "employer_core": {"family": "flat", "contribution_rate": "5%"},
                },
                "new_hires": {
                    "match": {"family": "deferral_based", "tiers": 1},
                    "employer_core": {"family": "none"},
                },
            },
        },
        {
            "plan_design_assignment": {
                "default_plan_design_id": "existing",
                "rules": [
                    {"cutoff": None, "plan_design_id": "new_hires"},
                    {"cutoff": "not-a-date", "plan_design_id": "other"},
                ],
            },
            "plan_design_parameters": "not-a-mapping",
        },
        {
            "plan_design_assignment": {
                "default_plan_design_id": "existing",
                "rules": [{"cutoff": "2020-01-01", "plan_design_id": "missing_design"}],
            },
            "plan_design_parameters": {
                "existing": {
                    "match": {"family": "none"},
                    "employer_core": {"family": "none"},
                }
            },
        },
    ],
)
def test_malformed_archived_plan_design_builds_provenance_without_new_findings(
    tmp_path: Path,
    legacy: bool,
    bad_design_fields: dict[str, object],
):
    import yaml

    run_dir = build_archive(tmp_path, legacy=legacy)
    effective = {
        "simulation": {"start_year": 2025, "end_year": 2025, "random_seed": 7},
        "plan_design_id": "plan-a",
        **bad_design_fields,
    }
    if legacy:
        (run_dir / "config.yaml").write_text(
            yaml.safe_dump(effective, sort_keys=False), encoding="utf-8"
        )
    else:
        recorder = ProvenanceRecorder(run_dir)
        manifest = recorder.read()
        manifest.configuration.effective = effective
        recorder.write(manifest)

    report = build_provenance_report(tmp_path, RUN_ID)
    # What the describer cannot word must not add findings: they are hashed and
    # decide the verification status of a run the engine accepted.
    assert not any(
        "plan_design" in finding.field_path for finding in report.missing_evidence
    )
    assert render_json(report)
    assert render_markdown(report)
    if report.plan_designs:
        assert any(
            "Not recorded" in item.match or "Not recorded" in item.core
            for item in report.plan_designs
        )
