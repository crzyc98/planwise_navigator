"""The review eval candidates list skips fixes already used or rejected."""

import importlib.util
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "review_eval_candidates", ROOT / "scripts/review_eval_candidates.py"
)
assert SPEC is not None and SPEC.loader is not None
candidates = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = candidates  # @dataclass looks its module up here
SPEC.loader.exec_module(candidates)


def test_cases_and_rejected_fixes_are_not_listed_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cases_file = tmp_path / "cases.json"
    cases_file.write_text(
        json.dumps(
            {
                "cases": [{"id": "x", "intro": "i1", "bugs": [{"fix": "aaaaaaaa11"}]}],
                "controls": [],
                "rejected": [{"fix": "bbbbbbbb22", "intro": "i2", "reason": "moved"}],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(candidates, "CASES_FILE", cases_file)
    log = "aaaaaaaa11\tfix: a\nbbbbbbbb22\tfix: b\ncccccccc33\tfix: c\n"
    monkeypatch.setattr(candidates, "git", lambda *args: log)
    examined: list[str] = []
    monkeypatch.setattr(
        candidates, "candidate_for", lambda sha, subject: examined.append(sha)
    )

    assert candidates.find_candidates("60 days ago") == []
    assert examined == ["cccccccc33"]


def test_rejected_entries_name_a_fix_intro_and_reason() -> None:
    spec = json.loads(candidates.CASES_FILE.read_text(encoding="utf-8"))
    for item in spec["rejected"]:
        assert item["fix"] and item["intro"] and item["reason"]
