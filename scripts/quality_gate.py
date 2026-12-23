"""Enforce the coverage and mutation thresholds and write their badge data.

The scores use exact counts, never rounded percentages. A mutant counts as
killed only when a test failed because of it: survivors, untested mutants,
timeouts and crashes all lower the score, and unchecked mutants fail the gate.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LINE_THRESHOLD = 99.0
BRANCH_THRESHOLD = 99.0
MUTATION_THRESHOLD = 80.0
KILLED_EXIT_CODES = frozenset({1, 3})
STATUS_BY_EXIT_CODE = {
    None: "not checked",
    0: "survived",
    1: "killed",
    3: "killed",
    5: "no tests",
    33: "no tests",
    -24: "timeout",
    24: "timeout",
    36: "timeout",
    152: "timeout",
    255: "timeout",
}


@dataclass(frozen=True, slots=True)
class Score:
    name: str
    slug: str
    passed: int
    total: int
    threshold: float

    @property
    def percent(self) -> float:
        return 100.0 * self.passed / self.total if self.total else 0.0

    @property
    def ok(self) -> bool:
        return self.total > 0 and self.passed * 100 >= self.threshold * self.total

    def describe(self) -> str:
        relation = "meets" if self.ok else "is below"
        return (
            f"{self.name}: {floor_percent(self)} ({self.passed}/{self.total}) "
            f"{relation} the {self.threshold:g}% threshold"
        )

    def badge(self) -> dict[str, Any]:
        return {
            "schemaVersion": 1,
            "label": self.name.lower(),
            "message": floor_percent(self),
            "color": "brightgreen" if self.ok else "red",
        }


def floor_percent(score: Score) -> str:
    """Round down so that a displayed value never overstates the result."""
    hundredths = 10_000 * score.passed // score.total if score.total else 0
    return f"{hundredths // 100}.{hundredths % 100:02d}%"


def coverage_scores(report: dict[str, Any]) -> tuple[Score, Score]:
    totals = report["totals"]
    return (
        Score(
            "Line coverage",
            "line-coverage",
            totals["covered_lines"],
            totals["num_statements"],
            LINE_THRESHOLD,
        ),
        Score(
            "Branch coverage",
            "branch-coverage",
            totals["covered_branches"],
            totals["num_branches"],
            BRANCH_THRESHOLD,
        ),
    )


def merge_mutants(directories: Sequence[Path]) -> dict[str, dict[str, int | None]]:
    """Combine shards: every mutant is known to all, but checked by only one."""
    modules: dict[str, dict[str, int | None]] = {}
    for directory in directories:
        for path in sorted(directory.rglob("*.py.meta")):
            module = path.relative_to(directory).as_posix().removesuffix(".meta")
            results = modules.setdefault(module, {})
            meta = json.loads(path.read_text(encoding="utf-8"))
            for mutant, exit_code in meta["exit_code_by_key"].items():
                if results.get(mutant) is None:
                    results[mutant] = exit_code
    return modules


def mutation_score(modules: dict[str, dict[str, int | None]]) -> Score:
    results = [code for mutants in modules.values() for code in mutants.values()]
    killed = sum(code in KILLED_EXIT_CODES for code in results)
    return Score(
        "Mutation score", "mutation-score", killed, len(results), MUTATION_THRESHOLD
    )


def status_counts(mutants: dict[str, int | None]) -> Counter[str]:
    return Counter(
        STATUS_BY_EXIT_CODE.get(code, "crashed") for code in mutants.values()
    )


def mutation_table(modules: dict[str, dict[str, int | None]]) -> list[str]:
    lines = [
        "| Module | Mutants | Killed | Survived | No tests | Timeout | Crashed "
        "| Not checked |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    statuses = ("killed", "survived", "no tests", "timeout", "crashed", "not checked")
    for module, mutants in sorted(modules.items()):
        if not mutants:
            continue
        counts = status_counts(mutants)
        cells = " | ".join(str(counts[status]) for status in statuses)
        lines.append(f"| `{module}` | {len(mutants)} | {cells} |")
    return lines


def write_badges(scores: Sequence[Score], directory: Path | None) -> None:
    if directory is None:
        return
    directory.mkdir(parents=True, exist_ok=True)
    for score in scores:
        path = directory / f"badge-{score.slug}.json"
        path.write_text(json.dumps(score.badge()) + "\n", encoding="utf-8")


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Enforce the quality thresholds.")
    parser.add_argument(
        "--badge-dir", type=Path, help="Write shields.io endpoint files here."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    coverage = commands.add_parser("coverage", help="Check a coverage JSON report.")
    coverage.add_argument("report", type=Path)
    mutation = commands.add_parser("mutation", help="Check mutmut result directories.")
    mutation.add_argument("directories", type=Path, nargs="+")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    unchecked = 0
    scores: tuple[Score, ...]
    if args.command == "coverage":
        scores = coverage_scores(json.loads(args.report.read_text(encoding="utf-8")))
    else:
        modules = merge_mutants(args.directories)
        scores = (mutation_score(modules),)
        unchecked = sum(
            status_counts(mutants)["not checked"] for mutants in modules.values()
        )
        print("\n".join(mutation_table(modules)))
        print()
    write_badges(scores, args.badge_dir)
    for score in scores:
        print(score.describe())
    if unchecked:
        print(f"Gate failed: {unchecked} mutants were not checked")
    return 0 if all(score.ok for score in scores) and not unchecked else 1


if __name__ == "__main__":
    raise SystemExit(main())
