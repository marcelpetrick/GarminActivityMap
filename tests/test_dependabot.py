import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / ".github" / "dependabot.yml"


def update_entries() -> dict[str, str]:
    text = CONFIG.read_text(encoding="utf-8").partition("\nupdates:\n")[2]
    parts = re.split(r'^  - package-ecosystem: "(.+)"$', text, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_both_ecosystems_are_updated() -> None:
    text = CONFIG.read_text(encoding="utf-8")

    assert re.findall(r"^version: .*$", text, flags=re.MULTILINE) == ["version: 2"]
    assert text.count("package-ecosystem:") == 2
    assert update_entries().keys() == {"pip", "github-actions"}


@pytest.mark.parametrize("ecosystem", ["pip", "github-actions"])
def test_updates_arrive_weekly_in_one_pull_request(ecosystem: str) -> None:
    entry = update_entries()[ecosystem]

    assert '\n    directory: "/"\n' in entry
    assert '\n    schedule:\n      interval: "weekly"\n' in entry
    assert "\n    open-pull-requests-limit: 2\n" in entry
    # A colon is added after the closing parenthesis: "build(deps): ...".
    assert '\n    commit-message:\n      prefix: "build(deps)"\n' in entry
    # A single group that matches everything keeps the PyQt6 packages together.
    assert re.fullmatch(
        r"      [a-z]+(-[a-z]+)*:\n"
        r'        applies-to: "version-updates"\n'
        r'        patterns:\n          - "\*"\n\s*',
        entry.partition("\n    groups:\n")[2],
    )
    # Naming a branch would exclude security updates from these options.
    assert "target-branch" not in entry
