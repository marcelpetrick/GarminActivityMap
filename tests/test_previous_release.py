from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "previousRelease.sh"


def git(repository: Path, *arguments: str) -> None:
    identity = ["-c", "user.name=Test User", "-c", "user.email=test@example.invalid"]
    subprocess.run(["git", *identity, *arguments], cwd=repository, check=True)


def commit(repository: Path, message: str) -> None:
    git(repository, "commit", "-q", "--allow-empty", "-m", message)


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    """Create v1 and v2 on the main line, v3 on a side branch, then a new commit."""
    git(tmp_path, "init", "-q", "-b", "master")
    for version in ("v0.0.1", "v0.0.2"):
        commit(tmp_path, version)
        git(tmp_path, "tag", "-a", version, "-m", version)
    git(tmp_path, "checkout", "-q", "-b", "side")
    commit(tmp_path, "side")
    git(tmp_path, "tag", "-a", "v0.0.3", "-m", "v0.0.3")
    git(tmp_path, "checkout", "-q", "master")
    commit(tmp_path, "new")
    return tmp_path


def previous_release(repository: Path, revision: str, published: str) -> str:
    result = subprocess.run(
        ["bash", str(SCRIPT), revision],
        cwd=repository,
        input=published,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


@pytest.mark.parametrize(
    ("published", "expected"),
    [
        ("v0.0.2\nv0.0.1\n", "v0.0.2\n"),
        # The tag v0.0.2 exists, but its publication failed.
        ("v0.0.1\n", "v0.0.1\n"),
        # A release from another branch is not an ancestor.
        ("v0.0.3\nv0.0.1\n", "v0.0.1\n"),
        # Without a published ancestor, the latest tag is the best start.
        ("v0.0.3\n", "v0.0.2\n"),
        ("", "v0.0.2\n"),
    ],
)
def test_notes_start_at_the_latest_published_ancestor(
    repository: Path, published: str, expected: str
) -> None:
    assert previous_release(repository, "HEAD", published) == expected


def test_own_tag_is_ignored_and_the_first_release_has_no_start(
    repository: Path,
) -> None:
    git(repository, "tag", "-a", "v0.0.4", "-m", "v0.0.4")

    assert previous_release(repository, "HEAD", "") == "v0.0.2\n"
    assert previous_release(repository, "v0.0.1", "v0.0.2\n") == ""
