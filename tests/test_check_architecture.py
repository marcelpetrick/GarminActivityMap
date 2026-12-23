from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "check_architecture", ROOT / "scripts" / "check_architecture.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_architecture = load_script()


def graph_for(root: Path, sources: dict[str, str]) -> dict[str, set[str]]:
    for package in ("activity_map", "garmin_export"):
        (root / package).mkdir()
    for name, source in sources.items():
        (root / name).write_text(source, encoding="utf-8")
    graph: dict[str, set[str]] = check_architecture.dependency_graph(
        check_architecture.python_modules()
    )
    return graph


@pytest.mark.parametrize(
    "statement",
    [
        "from . import widgets",
        "from .widgets import MapCanvas",
        "from activity_map import widgets",
        "from activity_map.widgets import MapCanvas",
        "import activity_map.widgets",
    ],
)
def test_every_import_form_of_a_forbidden_module_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statement: str
) -> None:
    monkeypatch.setattr(check_architecture, "ROOT", tmp_path)
    graph = graph_for(
        tmp_path,
        {"activity_map/render.py": statement, "activity_map/widgets.py": ""},
    )

    assert check_architecture.architecture_errors(graph) == [
        "activity_map.render must not import activity_map.widgets"
    ]


def test_cross_package_and_cyclic_imports_are_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(check_architecture, "ROOT", tmp_path)
    graph = graph_for(
        tmp_path,
        {
            "activity_map/a.py": "from . import b\nfrom garmin_export import cli",
            "activity_map/b.py": "from .a import name",
            "garmin_export/cli.py": "",
        },
    )

    assert check_architecture.architecture_errors(graph) == [
        "activity_map.a must not import garmin_export.cli",
        "cyclic dependency: activity_map.a -> activity_map.b -> activity_map.a",
    ]


@pytest.mark.parametrize("module", ["loader", "__main__"])
@pytest.mark.parametrize(
    "statement",
    ["import garmin_export", "from garmin_export import __version__"],
)
def test_importing_the_other_package_itself_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statement: str, module: str
) -> None:
    monkeypatch.setattr(check_architecture, "ROOT", tmp_path)
    graph = graph_for(
        tmp_path,
        {f"activity_map/{module}.py": statement, "garmin_export/__init__.py": ""},
    )

    assert check_architecture.architecture_errors(graph) == [
        f"activity_map.{module} must not import garmin_export"
    ]


def test_relative_imports_in_a_package_file_stay_in_the_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(check_architecture, "ROOT", tmp_path)
    graph = graph_for(
        tmp_path,
        {"activity_map/__init__.py": "from .geo import x", "activity_map/geo.py": ""},
    )

    assert graph == {"activity_map": {"activity_map.geo"}, "activity_map.geo": set()}


def test_unrelated_imports_resolve_to_nothing_local() -> None:
    node = ast.parse("from collections import abc").body[0]
    assert isinstance(node, ast.ImportFrom)
    resolved = check_architecture.resolve_import_from("activity_map", "x.y", node)
    assert resolved == "collections"


def test_repository_itself_respects_the_architecture(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert check_architecture.main() == 0
    assert "Architecture checks passed" in capsys.readouterr().out
