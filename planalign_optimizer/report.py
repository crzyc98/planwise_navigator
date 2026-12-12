"""Human-readable optimizer run reporting."""

from __future__ import annotations

from pathlib import Path

from planalign_core.markdown import markdown_code

from .metrics import IRS_COMPLIANCE_PASS_NOTE
from .models import OptimizerRun


def write_report(run: OptimizerRun, output_dir: Path) -> Path:
    """Write ranking, Pareto, failure, and binding-constraint summaries."""
    lines = [
        "# Plan-Design Optimizer Report",
        "",
        f"- Run ID: {markdown_code(run.run_id)}",
        f"- Search seed: `{run.search_seed}`",
        f"- Evaluated candidates: {sum(candidate.is_duplicate_of is None for candidate in run.candidates)} / {run.max_runs}",
        f"- Candidate rows: {len(run.candidates)}",
        "",
        "## Results",
        "",
    ]
    if run.ranked_feasible:
        lines.extend(
            [
                "Feasible candidates, best first:",
                "",
                *[
                    f"{index}. {markdown_code(candidate_id)}"
                    for index, candidate_id in enumerate(run.ranked_feasible, 1)
                ],
            ]
        )
    elif run.pareto_frontier:
        lines.extend(
            [
                "Pareto-efficient candidates:",
                "",
                *[f"- {markdown_code(item)}" for item in run.pareto_frontier],
            ]
        )
    else:
        lines.append("Zero candidates satisfied every constraint.")
    if run.binding_infeasible_constraints:
        lines.extend(
            [
                "",
                "Binding constraints never satisfied:",
                "",
                *[
                    f"- {markdown_code(metric)}"
                    for metric in run.binding_infeasible_constraints
                ],
            ]
        )
    spec = getattr(run, "objective_constraint_spec", None)
    constraints = spec.constraints if spec is not None else ()
    if any(constraint.metric == "irs_compliance_pass" for constraint in constraints):
        lines.extend(["", f"Note: {IRS_COMPLIANCE_PASS_NOTE}"])
    lines.extend(
        [
            "",
            "## Candidate Ledger",
            "",
            "See `candidates.csv` for every feasible, infeasible, non-evaluable, failed, and reused candidate.",
        ]
    )
    path = output_dir / "report.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
