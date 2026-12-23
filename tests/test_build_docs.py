from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_build_docs_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "build_docs", ROOT / "scripts" / "build_docs.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_bundle_contains_every_linked_repository_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build_docs = load_build_docs_module()
    root = tmp_path / "repository"
    output = root / "build" / "docs"
    for directory in ("docs", "media"):
        (root / directory).mkdir(parents=True)
    (root / "README.md").write_text(
        "![Map](media/map.png) [License](LICENSE) [Guide](docs/guide.md) "
        "[Gone](missing.txt) [Outside](../outside.txt)\n",
        encoding="utf-8",
    )
    (root / "docs" / "guide.md").write_text(
        "[Map](../media/map.png) [Site](https://example.invalid/a)\n", encoding="utf-8"
    )
    (root / "media" / "map.png").write_bytes(b"\x89PNG synthetic")
    (root / "LICENSE").write_text("Synthetic license\n", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("private\n", encoding="utf-8")
    monkeypatch.setattr(build_docs, "ROOT", root)
    monkeypatch.setattr(build_docs, "DOCUMENTS_DIR", root / "docs")
    monkeypatch.setattr(build_docs, "OUTPUT_DIR", output)
    monkeypatch.setattr(build_docs, "README", root / "README.md")

    copied = build_docs._copy_markdown_documents()

    assert copied == [output / "README.md", output / "guide.md"]
    assert {path.name for path in output.iterdir()} == {
        "README.md",
        "guide.md",
        "map.png",
        "LICENSE",
    }
    assert (output / "map.png").read_bytes() == b"\x89PNG synthetic"
    assert (output / "README.md").read_text(encoding="utf-8") == (
        "![Map](map.png) [License](LICENSE) [Guide](guide.md) "
        "[Gone](missing.txt) [Outside](../outside.txt)\n"
    )
    assert (output / "guide.md").read_text(encoding="utf-8") == (
        "[Map](map.png) [Site](https://example.invalid/a)\n"
    )


def test_rewrite_links_flattens_links_to_bundled_documents(tmp_path: Path) -> None:
    build_docs = load_build_docs_module()
    readme = tmp_path / "README.md"
    guide = tmp_path / "docs" / "guide.md"
    bundled = {readme.resolve(), guide.resolve()}

    readme_text = build_docs.rewrite_links(
        "See [guide](docs/guide.md#setup) and [plan](plan.md).",
        readme,
        bundled,
    )
    guide_text = build_docs.rewrite_links(
        "Back to [README](../README.md), or [site](https://example.invalid/a.md).",
        guide,
        bundled,
    )

    assert readme_text == "See [guide](guide.md#setup) and [plan](plan.md)."
    assert guide_text == (
        "Back to [README](README.md), or [site](https://example.invalid/a.md)."
    )
