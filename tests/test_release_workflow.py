from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"


def test_release_completion_is_detected_by_release_not_tag() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    detection = workflow.index("gh release view")
    tag_step = workflow.index("Create or verify the annotated tag")
    publication = workflow.index("gh release create")

    assert detection < tag_step < publication
    assert "Tag %s already exists; bump VERSION" not in workflow


def test_release_notes_cover_every_commit_since_the_previous_release() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert "git describe --tags --abbrev=0 --match 'v*'" in workflow
    assert "git log --reverse --no-merges" in workflow
    assert "git log -1" not in workflow


def test_only_master_can_publish() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert "if: github.ref == 'refs/heads/master'" in workflow


def test_existing_tag_is_verified_and_reused_for_recovery() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert "refs/tags/${TAG}^{}" in workflow
    assert '"${REMOTE_TAG_COMMIT}" != "${GITHUB_SHA}"' in workflow
    assert "Reusing existing tag" in workflow


def test_release_waits_for_the_mutation_score() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert "uses: ./.github/workflows/mutation.yml" in workflow
    assert "needs: mutation" in workflow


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
