from __future__ import annotations

import os
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHELL_FILES = (
    "quickRun.sh",
    "exportGarminYears.sh",
    "scripts/first.sh",
    "scripts/second.sh",
)


def run_pipeline_function(
    directory: Path, commands: str
) -> subprocess.CompletedProcess[str]:
    """Run commands after the pipeline's function definitions, without its steps."""
    pipeline = (ROOT / "localPipeline.sh").read_text(encoding="utf-8")
    definitions = pipeline.partition("\nrun_step ")[0]
    (directory / "scripts").mkdir()
    for name in SHELL_FILES:
        path = directory / name
        path.write_text("#!/usr/bin/env bash\ntrue\n", encoding="utf-8")
        path.chmod(0o755)
    script = directory / "localPipeline.sh"
    script.write_text(
        f"{definitions}\nactivate_venv() {{ :; }}\npython() {{ :; }}\n{commands}\n",
        encoding="utf-8",
    )
    return subprocess.run(
        ["bash", str(script)],
        check=False,
        capture_output=True,
        text=True,
        env={**os.environ, "ACTIVITY_MAP_SETTINGS_PATH": "/user/settings.json"},
    )


def test_lint_accepts_valid_shell_files(tmp_path: Path) -> None:
    result = run_pipeline_function(tmp_path, 'lint && printf "%s" "$STEP_DETAIL"')

    assert result.returncode == 0
    assert result.stdout == "0 violations; shell syntax OK"


@pytest.mark.parametrize("broken", SHELL_FILES)
def test_lint_checks_the_syntax_of_every_shell_file(
    tmp_path: Path, broken: str
) -> None:
    result = run_pipeline_function(
        tmp_path,
        f"printf 'if then\\n' > {broken}\n"
        'lint; status=$?; printf "%s" "$STEP_DETAIL"; exit "$status"',
    )

    assert result.returncode == 1
    assert result.stdout == f"shell syntax error in {broken}"


def test_smoke_run_uses_temporary_settings(tmp_path: Path) -> None:
    result = run_pipeline_function(
        tmp_path,
        'python() { printf "%s %s\\n" "$*" "$ACTIVITY_MAP_SETTINGS_PATH" >> calls; }\n'
        'run_smoke && printf "%s" "$tmp_dir"',
    )

    assert result.returncode == 0
    assert (tmp_path / "calls").read_text(encoding="utf-8").splitlines() == [
        "-m garmin_export --help /user/settings.json",
        f"-m activity_map --smoke-test {result.stdout}/settings.json",
    ]


def test_package_build_requires_consistent_versions(tmp_path: Path) -> None:
    result = run_pipeline_function(
        tmp_path,
        'python() { [ "$1" != scripts/check_version.py ]; }\n'
        'build; status=$?; printf "%s" "$STEP_DETAIL"; exit "$status"',
    )

    assert result.returncode == 1
    assert result.stdout == "version check failed"


def test_requirements_match_the_package_dependencies() -> None:
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    manifest = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert requirements.splitlines() == manifest["project"]["dependencies"]
