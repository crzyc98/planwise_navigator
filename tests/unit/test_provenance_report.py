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
    build_archive(tmp_path)
    report = build_provenance_report(tmp_path, RUN_ID)
    assert report.evidence.plan_designs is None
    rendered_json = render_json(report)
    rendered_md = render_markdown(report)
    assert '"plan_designs"' not in rendered_json
    assert b'"plan_designs"' not in canonical_payload(report)
    assert "Assigned plan designs" not in rendered_md
    assert "- Plan design: plan-a\n- Simulation years: 2025–2025" in rendered_md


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
    assert report.evidence.plan_designs is not None
    assert [item.model_dump() for item in report.evidence.plan_designs] == [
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
    assert hashlib.sha256(canonical_payload(report)).hexdigest() == report.digest.value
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
    assert report.evidence.plan_designs is not None
    for item in report.evidence.plan_designs:
        assert item.match == "No match (off for everyone)."
        assert item.core == "No core contribution (off for everyone)."
