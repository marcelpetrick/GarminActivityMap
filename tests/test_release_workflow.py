import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"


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

    assert list(jobs) == ["version", "mutation", "release"]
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
    }
    assert "\n        id: check\n" in jobs["version"]
    for output in ("version", "released"):
        declaration = f"\n      {output}: ${{{{ steps.check.outputs.{output} }}}}\n"
        assert declaration in jobs["version"]
        assert re.search(
            rf"printf '{output}=%s\\n' .* \| tee -a \"\$\{{GITHUB_OUTPUT\}}\"",
            jobs["version"],
        )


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
