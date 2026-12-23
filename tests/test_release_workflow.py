import os
import re
import subprocess
from pathlib import Path
from textwrap import dedent
from urllib.parse import quote

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
BADGES = (
    "badge-branch-coverage.json",
    "badge-line-coverage.json",
    "badge-mutation-score.json",
)


def workflow_jobs() -> dict[str, str]:
    text = WORKFLOW.read_text(encoding="utf-8").partition("\njobs:\n")[2]
    parts = re.split(r"^  (\w+):$", text, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def needed_jobs(job: str) -> set[str]:
    match = re.search(r"^    needs: (.*)$", job, flags=re.MULTILINE)
    return set(re.findall(r"\w+", match[1])) if match else set()


def test_release_completion_is_detected_by_release_not_tag() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    detection = workflow.index("gh release view")
    tag_step = workflow.index("Create or verify the annotated tag")
    publication = workflow.index("gh release create")

    assert detection < tag_step < publication
    assert "Tag %s already exists; bump VERSION" not in workflow


def test_release_notes_cover_every_commit_since_the_previous_release() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert "gh release list --exclude-drafts" in workflow
    assert 'bash scripts/previousRelease.sh "${GITHUB_SHA}"' in workflow
    assert "git log --reverse --no-merges" in workflow
    assert "git log -1" not in workflow


def test_only_master_can_publish() -> None:
    jobs = workflow_jobs()

    assert "\n    if: github.ref == 'refs/heads/master'\n" in jobs["version"]
    assert all(
        "version" in needed_jobs(jobs[name]) for name in jobs.keys() - {"version"}
    )


def test_existing_tag_is_verified_and_reused_for_recovery() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert "refs/tags/${TAG}^{}" in workflow
    assert '"${REMOTE_TAG_COMMIT}" != "${GITHUB_SHA}"' in workflow
    assert "Reusing existing tag" in workflow


def test_release_waits_for_the_mutation_score() -> None:
    jobs = workflow_jobs()

    assert "uses: ./.github/workflows/mutation.yml" in jobs["mutation"]
    assert needed_jobs(jobs["release"]) == {"version", "mutation"}


def test_version_is_checked_before_the_mutation_tests() -> None:
    jobs = workflow_jobs()
    unreleased = "\n    if: needs.version.outputs.released == 'false'\n"

    assert list(jobs) == ["version", "mutation", "release", "badges"]
    assert "python scripts/check_version.py" in jobs["version"]
    assert "gh release view" in jobs["version"]
    assert needed_jobs(jobs["version"]) == set()
    assert needed_jobs(jobs["mutation"]) == {"version"}
    # The score is enforced on every push, so nothing may skip this job.
    assert "    if:" not in jobs["mutation"]
    assert unreleased in jobs["release"]


def test_used_job_outputs_are_declared_and_written() -> None:
    jobs = workflow_jobs()
    used = {
        (name, source, output)
        for name, job in jobs.items()
        for source, output in re.findall(r"needs\.(\w+)\.outputs\.(\w+)", job)
    }

    assert used == {
        ("release", "version", "released"),
        ("release", "version", "version"),
        ("badges", "version", "released"),
        ("badges", "version", "version"),
    }
    assert "\n        id: check\n" in jobs["version"]
    for output in ("version", "released"):
        declaration = f"\n      {output}: ${{{{ steps.check.outputs.{output} }}}}\n"
        assert declaration in jobs["version"]
        assert re.search(
            rf"printf '{output}=%s\\n' .* \| tee -a \"\$\{{GITHUB_OUTPUT\}}\"",
            jobs["version"],
        )


def step_script(job: str, name: str) -> str:
    step = job.partition(f"      - name: {name}\n")[2].partition("\n      - name: ")[0]
    return dedent(step.partition("        run: |\n")[2])


def git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments], cwd=repository, check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


@pytest.fixture
def origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a bare repository whose master has one commit."""
    # The step must not depend on the Git configuration of this machine.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    bare = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "master", str(bare))
    seed = tmp_path / "seed"
    git(tmp_path, "init", "-q", "-b", "master", str(seed))
    identity = ("-c", "user.name=Test User", "-c", "user.email=test@example.invalid")
    git(seed, *identity, "commit", "-q", "--allow-empty", "-m", "initial")
    git(seed, "push", "-q", str(bare), "master")
    return bare


def publish_badges(checkout: Path, content: str, tag: str) -> int:
    assets = checkout / "release-assets"
    assets.mkdir(exist_ok=True)
    for name in (*BADGES, "SHA256SUMS"):
        (assets / name).write_text(f"{content} {name}\n", encoding="utf-8")
    script = step_script(workflow_jobs()["badges"], "Publish the badge data")
    result = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=checkout,
        env={**os.environ, "TAG": tag},
        check=False,
    )
    return result.returncode


def test_badge_data_is_committed_to_its_own_branch(
    origin: Path, tmp_path: Path
) -> None:
    master = git(origin, "rev-parse", "master")
    # Both clones predate the branch, so the second run has to fetch it.
    checkouts = [tmp_path / "first", tmp_path / "second"]
    for checkout in checkouts:
        git(tmp_path, "clone", "-q", str(origin), str(checkout))

    tips = []
    for checkout, tag in zip(checkouts, ("v0.0.9", "v0.0.10"), strict=True):
        assert publish_badges(checkout, checkout.name, tag) == 0
        tips.append(git(origin, "rev-parse", "badges"))
        assert git(origin, "ls-tree", "--name-only", "badges").split() == list(BADGES)
        for name in BADGES:
            assert git(origin, "show", f"badges:{name}") == f"{checkout.name} {name}"
        assert git(checkout, "rev-parse", "HEAD") == master
        assert git(checkout, "symbolic-ref", "HEAD") == "refs/heads/master"
        assert git(checkout, "status", "--porcelain") == "?? release-assets/"

    first, second = tips
    history = git(origin, "rev-list", "--parents", "badges").splitlines()
    assert history == [f"{second} {first}", first]
    assert git(origin, "rev-parse", "master") == master


def test_rerun_keeps_badge_data_of_the_same_or_a_newer_release(
    origin: Path, tmp_path: Path
) -> None:
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", str(origin), str(checkout))
    assert publish_badges(checkout, "old", "v0.0.9") == 0
    assert publish_badges(checkout, "current", "v0.0.10") == 0
    tip = git(origin, "rev-parse", "badges")

    for tag in ("v0.0.9", "v0.0.10"):
        assert publish_badges(checkout, "rerun", tag) == 0
        assert git(origin, "rev-parse", "badges") == tip

    # A commit made by hand on the branch must not disable the protection.
    identity = ("-c", "user.name=Test User", "-c", "user.email=test@example.invalid")
    manual = git(
        checkout, *identity, "commit-tree", f"{tip}^{{tree}}", "-p", tip, "-m", "fix"
    )
    git(checkout, "push", "-q", "origin", f"{manual}:refs/heads/badges")
    assert publish_badges(checkout, "rerun", "v0.0.9") == 0
    assert git(origin, "rev-parse", "badges") == manual

    assert publish_badges(checkout, "next", "v0.1.0") == 0
    assert git(origin, "show", f"badges:{BADGES[0]}") == f"next {BADGES[0]}"


def test_badge_data_is_not_published_when_the_remote_is_unreachable(
    origin: Path, tmp_path: Path
) -> None:
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", str(origin), str(checkout))
    git(checkout, "remote", "set-url", "origin", str(tmp_path / "missing.git"))

    assert publish_badges(checkout, "new", "v0.0.1") != 0


def test_badge_branch_is_pushed_after_publication_without_force() -> None:
    jobs = workflow_jobs()
    script = step_script(jobs["badges"], "Publish the badge data")

    assert "gh release create" in jobs["release"]
    assert needed_jobs(jobs["badges"]) == {"version", "release"}
    assert re.findall(r"git push.*", script) == [
        'git push origin "${COMMIT}:${BRANCH}"'
    ]
    assert "cp build/badges/badge-*.json release-assets/" in jobs["release"]


def test_badge_job_can_repair_the_badges_of_an_existing_release() -> None:
    job = workflow_jobs()["badges"]

    # Without a status function, the skipped release job would skip this one too.
    assert (
        "\n    if: >-\n"
        "      !cancelled() && (needs.release.result == 'success' ||\n"
        "      needs.version.outputs.released == 'true')\n"
    ) in job
    assert "\n    permissions:\n      contents: write\n" in job
    assert "\n      TAG: v${{ needs.version.outputs.version }}\n" in job
    # The values come from the release, not from a new measurement.
    assert re.findall(r"gh release .*", job) == [
        "gh release download \"${TAG}\" --pattern 'badge-*.json' --dir release-assets"
    ]
    assert job.index("gh release download") < job.index("git push")
    assert "download-artifact" not in job


def test_readme_badges_read_the_badge_branch() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    repository = "marcelpetrick/GarminActivityMap"
    badges = re.findall(
        r"\(https://img\.shields\.io/endpoint\?url=([^)]+)\)\]\(([^)]+)\)", readme
    )

    assert sorted(badges) == [
        (
            quote(f"https://raw.githubusercontent.com/{repository}/badges/{name}", ""),
            f"https://github.com/{repository}/releases/latest",
        )
        for name in BADGES
    ]


def test_mutation_shards_cover_every_production_module() -> None:
    workflow = WORKFLOW.with_name("mutation.yml").read_text(encoding="utf-8")
    modules = {
        path.stem
        for path in (ROOT / "activity_map").glob("*.py")
        if path.stem not in {"__init__", "__main__", "models"}
    }

    missing = {name for name in modules if f"activity_map.{name}*" not in workflow}

    assert not missing
    assert "garmin_export.*" in workflow
