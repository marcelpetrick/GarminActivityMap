from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "quality_gate", ROOT / "scripts" / "quality_gate.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gate = load_script()


def coverage_report(path: Path, lines: int, branches: int) -> Path:
    totals = {
        "covered_lines": lines,
        "num_statements": 1_000,
        "covered_branches": branches,
        "num_branches": 1_000,
    }
    path.write_text(json.dumps({"totals": totals}), encoding="utf-8")
    return path


def shard(directory: Path, results: dict[str, int | None]) -> Path:
    path = directory / "activity_map" / "geo.py.meta"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"exit_code_by_key": results}), encoding="utf-8")
    return directory


@pytest.mark.parametrize(
    ("lines", "branches", "status"),
    [(990, 990, 0), (989, 1_000, 1), (1_000, 989, 1)],
)
def test_line_and_branch_coverage_are_independent_gates(
    tmp_path: Path, lines: int, branches: int, status: int
) -> None:
    report = coverage_report(tmp_path / "coverage.json", lines, branches)

    assert gate.main(["coverage", str(report)]) == status


def test_badges_show_measured_values_rounded_down(tmp_path: Path) -> None:
    report = coverage_report(tmp_path / "coverage.json", 999, 985)

    gate.main(["--badge-dir", str(tmp_path / "badges"), "coverage", str(report)])

    line = json.loads((tmp_path / "badges" / "badge-line-coverage.json").read_text())
    branch = json.loads(
        (tmp_path / "badges" / "badge-branch-coverage.json").read_text()
    )
    assert line == {
        "schemaVersion": 1,
        "label": "line coverage",
        "message": "99.90%",
        "color": "brightgreen",
    }
    assert branch["message"] == "98.50%"
    assert branch["color"] == "red"
    assert gate.floor_percent(gate.Score("", "", 98_999, 100_000, 99.0)) == "98.99%"


def test_shards_are_merged_and_only_real_kills_count(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = shard(tmp_path / "a", {"1": 1, "2": 3, "3": 1, "4": 1, "5": None})
    second = shard(tmp_path / "b", {"1": None, "2": None, "3": None, "5": 36})

    assert gate.main(["mutation", str(first), str(second)]) == 0
    output = capsys.readouterr().out
    assert "| `activity_map/geo.py` | 5 | 4 | 0 | 0 | 1 | 0 | 0 |" in output
    assert "Mutation score: 80.00% (4/5) meets the 80% threshold" in output


@pytest.mark.parametrize("exit_code", [0, 5, 24, 33, 36, -11, -9, 99])
def test_every_other_outcome_lowers_the_score(tmp_path: Path, exit_code: int) -> None:
    directory = shard(tmp_path, {"1": 1, "2": exit_code})

    assert gate.main(["mutation", str(directory)]) == 1


def test_unchecked_or_missing_mutants_fail_the_gate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    results: dict[str, int | None] = {str(number): 1 for number in range(99)}
    directory = shard(tmp_path / "a", {**results, "last": None})
    empty = tmp_path / "empty"
    empty.mkdir()

    assert gate.main(["mutation", str(directory)]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "| Module | Mutants | Killed | Survived | No tests | Timeout | Crashed "
        "| Not checked |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
        "| `activity_map/geo.py` | 100 | 99 | 0 | 0 | 0 | 0 | 1 |",
        "",
        "Mutation score: 99.00% (99/100) meets the 80% threshold",
        "Gate failed: 1 mutants were not checked",
    ]
    assert gate.main(["mutation", str(empty)]) == 1
