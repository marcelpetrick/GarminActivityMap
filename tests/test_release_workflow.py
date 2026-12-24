import json
import os
import re
import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from typing import TypedDict
from urllib.parse import quote

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
BADGES = (
    "badge-branch-coverage.json",
    "badge-line-coverage.json",
    "badge-mutation-score.json",
)
ASSETS = (*BADGES, "SHA256SUMS")


def workflow_jobs() -> dict[str, str]:
    text = WORKFLOW.read_text(encoding="utf-8").partition("\njobs:\n")[2]
    parts = re.split(r"^  (\w+):$", text, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def needed_jobs(job: str) -> set[str]:
    match = re.search(r"^    needs: (.*)$", job, flags=re.MULTILINE)
    return set(re.findall(r"\w+", match[1])) if match else set()


def test_release_completion_is_detected_by_release_not_tag() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    detection = workflow.index("gh release list --exclude-drafts")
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
    assert "gh release list --exclude-drafts" in jobs["version"]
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
    for name in ASSETS:
        (assets / name).write_text(f"{content} {name}\n", encoding="utf-8")
    script = step_script(workflow_jobs()["badges"], "Publish the badge data")
    result = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=checkout,
        env={**os.environ, "TAG": tag},
        check=False,
    )
    return result.returncode


# Stands in for gh. The releases are kept in a JSON file; FAKE_GH_FAIL names the
# operation that is interrupted. Like a killed process, it cleans nothing up.
FAKE_GH = """\
import json, os, re, sys
from pathlib import Path

state = Path(os.environ["FAKE_GH_STATE"])
releases = json.loads(state.read_text(encoding="utf-8"))
arguments = sys.argv[1:]
command = " ".join(arguments[:2])
fail = os.environ["FAKE_GH_FAIL"]


def save():
    state.write_text(json.dumps(releases), encoding="utf-8")


def interrupt(operation):
    if fail == operation:
        save()
        sys.exit(f"interrupted: {operation}")


def publish(release, latest):
    if latest:
        for other in releases:
            other["latest"] = False
    release.update(draft=False, latest=latest)


if command == "release list":
    interrupt("list")
    assert "--exclude-drafts" in arguments
    print(*(r["tag"] for r in releases if not r["draft"]), sep="\\n")
elif command == "release view":
    sys.exit(all(r["tag"] != arguments[2] for r in releases))
elif command == "release create":
    tag = arguments[2]
    if any(r["tag"] == tag and not r["draft"] for r in releases):
        sys.exit(f"a release with the same tag name already exists: {tag}")
    interrupt("create")
    number = max((r["id"] for r in releases), default=0) + 1
    release = dict(id=number, tag=tag, draft=True, latest=False, assets={})
    releases.append(release)
    for name in filter(lambda a: a.startswith("release-assets/"), arguments):
        release["assets"][Path(name).name] = Path(name).read_text(encoding="utf-8")
        interrupt("upload")
    if "--draft" not in arguments:
        publish(release, True)
elif command == "release edit":
    interrupt("publish")
    assert arguments[3] == "--draft=false"
    drafts = [r for r in releases if r["tag"] == arguments[2] and r["draft"]]
    publish(drafts[0], {"--latest=true": True, "--latest=false": False}[arguments[4]])
    interrupt("response")
elif command == "api --paginate":
    pattern = r'select\\(.draft and .tag_name == "(.+)"\\) \\| .id$'
    tag = re.search(pattern, arguments[-1])[1]
    print(*(r["id"] for r in releases if r["draft"] and r["tag"] == tag), sep="\\n")
elif arguments[:3] == ["api", "--method", "DELETE"]:
    number = int(arguments[3].rpartition("/releases/")[2])
    releases = [r for r in releases if r["id"] != number]
else:
    sys.exit(f"unexpected call: {arguments}")
save()
"""


class Release(TypedDict):
    id: int
    tag: str
    draft: bool
    latest: bool
    assets: dict[str, str]


class FakeGitHub:
    """Runs workflow steps in a directory against a fake gh."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.state = directory / "releases.json"
        self.save([])
        commands = directory / "bin"
        commands.mkdir()
        (directory / "gh.py").write_text(FAKE_GH, encoding="utf-8")
        gh = commands / "gh"
        gh.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{directory / "gh.py"}" "$@"\n',
            encoding="utf-8",
        )
        gh.chmod(0o755)
        (directory / "release-assets").mkdir()

    def releases(self) -> list[Release]:
        releases: list[Release] = json.loads(self.state.read_text(encoding="utf-8"))
        return releases

    def save(self, releases: list[Release]) -> None:
        self.state.write_text(json.dumps(releases), encoding="utf-8")

    def run(
        self, job: str, step: str, cwd: Path, fail: str, **variables: str
    ) -> subprocess.CompletedProcess[str]:
        script = step_script(workflow_jobs()[job], step)
        return subprocess.run(
            ["bash", "-e", "-c", script],
            cwd=cwd,
            env={
                **os.environ,
                "PATH": f"{self.directory / 'bin'}{os.pathsep}{os.environ['PATH']}",
                "FAKE_GH_STATE": str(self.state),
                "FAKE_GH_FAIL": fail,
                "GITHUB_REPOSITORY": "example/project",
                "GITHUB_SHA": "0" * 40,
                **variables,
            },
            check=False,
            capture_output=True,
            text=True,
        )

    def publish(self, content: str, tag: str = "v0.0.10", fail: str = "") -> int:
        for name in ASSETS:
            asset = self.directory / "release-assets" / name
            asset.write_text(content, encoding="utf-8")
        step = "Publish the GitHub release"
        return self.run("release", step, self.directory, fail, TAG=tag).returncode

    def check(self, fail: str = "") -> str | None:
        """Return the output of the version job, or nothing if it failed."""
        output = self.directory / "output"
        output.unlink(missing_ok=True)
        step = "Verify the version and look for its GitHub release"
        result = self.run("version", step, ROOT, fail, GITHUB_OUTPUT=str(output))
        if result.returncode:
            return None
        return output.read_text(encoding="utf-8").rpartition("released=")[2].strip()


@pytest.fixture
def github(tmp_path: Path) -> FakeGitHub:
    return FakeGitHub(tmp_path)


def published(number: int, tag: str, content: str, *, latest: bool = True) -> Release:
    assets = dict.fromkeys(ASSETS, content)
    return Release(id=number, tag=tag, draft=False, latest=latest, assets=assets)


@pytest.mark.parametrize("fail", ["list", "create", "upload", "publish"])
def test_interrupted_publication_stays_hidden_and_a_rerun_completes_it(
    github: FakeGitHub, fail: str
) -> None:
    older = published(1, "v0.0.9", "older")
    github.save([older])

    assert github.publish("first", fail=fail) != 0
    assert [release for release in github.releases() if not release["draft"]] == [older]

    # The draft is replaced as a whole, so old and new files are never mixed.
    assert github.publish("second") == 0
    assert github.releases() == [
        {**older, "latest": False},
        published(2, "v0.0.10", "second"),
    ]


def test_rerun_leaves_a_published_release_unchanged(github: FakeGitHub) -> None:
    # The release was published, but the job failed before it could notice.
    assert github.publish("first", fail="response") != 0
    before = github.releases()
    assert before == [published(1, "v0.0.10", "first")]

    assert github.publish("second") == 0
    assert github.releases() == before


def test_late_rerun_of_an_old_version_does_not_become_the_latest_release(
    github: FakeGitHub,
) -> None:
    assert github.publish("old", "v0.0.9", fail="upload") != 0
    # A later push publishes its own version and ignores the foreign draft.
    assert github.publish("new", "v0.0.10") == 0
    assert [release["tag"] for release in github.releases()] == ["v0.0.9", "v0.0.10"]

    assert github.publish("old", "v0.0.9") == 0
    assert github.releases() == [
        published(2, "v0.0.10", "new"),
        published(3, "v0.0.9", "old", latest=False),
    ]


def test_only_a_published_release_counts_as_released(github: FakeGitHub) -> None:
    tag = f"v{(ROOT / 'VERSION').read_text(encoding='utf-8').strip()}"
    # A longer version with the same beginning is a different release.
    github.save([published(1, f"{tag}0", "other")])
    assert github.check() == "false"

    assert github.publish("first", tag, fail="publish") != 0
    assert github.check() == "false"

    assert github.publish("second", tag) == 0
    assert github.check() == "true"
    # A failed lookup must not look like a missing release.
    assert github.check(fail="list") is None


def test_tag_is_created_once_and_never_moved(
    origin: Path, tmp_path: Path, github: FakeGitHub
) -> None:
    step = "Create or verify the annotated tag"
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", str(origin), str(checkout))
    commit = git(checkout, "rev-parse", "HEAD")

    def tag(sha: str) -> int:
        result = github.run("release", step, checkout, "", TAG="v0.0.1", GITHUB_SHA=sha)
        return result.returncode

    assert tag(commit) == 0
    created = git(origin, "rev-parse", "v0.0.1")
    assert git(origin, "rev-parse", "v0.0.1^{commit}") == commit
    assert tag(commit) == 0
    assert tag("1" * 40) != 0
    assert git(origin, "rev-parse", "v0.0.1") == created


def test_publication_is_the_last_step_of_the_release_job() -> None:
    steps = re.findall(
        r"^      - name: (.*)$", workflow_jobs()["release"], re.MULTILINE
    )

    # A failure after it would leave the job red although the release is public.
    assert steps[-3:] == [
        "Upload release assets as a workflow artifact",
        "Create or verify the annotated tag",
        "Publish the GitHub release",
    ]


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
