from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "check_version", ROOT / "scripts" / "check_version.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_version = load_script()


@pytest.mark.parametrize(
    ("version", "package", "module", "status", "output", "error"),
    [
        ("1.2.3", "1.2.3", '__version__ = "1.2.3"', 0, "1.2.3\n", ""),
        (
            "1.2.4",
            "1.2.3",
            '__version__ = "1.2.4"',
            1,
            "",
            "Version mismatch: VERSION=1.2.4, pyproject.toml=1.2.3, "
            "activity_map=1.2.4\n",
        ),
        (
            "1.2.4",
            "1.2.4",
            '__version__ = "1.2.3"',
            1,
            "",
            "Version mismatch: VERSION=1.2.4, pyproject.toml=1.2.4, "
            "activity_map=1.2.3\n",
        ),
        (
            "1.2.4",
            "1.2.4",
            "",
            1,
            "",
            "Version mismatch: VERSION=1.2.4, pyproject.toml=1.2.4, "
            "activity_map=missing\n",
        ),
        (
            "1.2",
            "1.2",
            '__version__ = "1.2"',
            1,
            "",
            "VERSION is not a semantic version: 1.2\n",
        ),
    ],
)
def test_all_declared_versions_must_agree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    version: str,
    package: str,
    module: str,
    status: int,
    output: str,
    error: str,
) -> None:
    (tmp_path / "activity_map").mkdir()
    (tmp_path / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nversion = "{package}"\n', encoding="utf-8"
    )
    (tmp_path / "activity_map" / "__init__.py").write_text(
        f'"""Package."""\n\n{module}\n', encoding="utf-8"
    )
    monkeypatch.setattr(check_version, "ROOT", tmp_path)

    assert check_version.main() == status

    captured = capsys.readouterr()
    assert captured.out == output
    assert captured.err == error


def test_repository_declares_one_version() -> None:
    assert check_version.main() == 0
