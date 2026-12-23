"""Print the project version if every file that declares it agrees."""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SEMVER = re.compile(r"\d+\.\d+\.\d+", re.ASCII)
MODULE_VERSION = re.compile(r'^__version__ = "(.*)"$', re.MULTILINE)


def declared_versions() -> dict[str, str]:
    manifest = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    module = (ROOT / "activity_map" / "__init__.py").read_text(encoding="utf-8")
    match = MODULE_VERSION.search(module)
    return {
        "VERSION": (ROOT / "VERSION").read_text(encoding="utf-8").strip(),
        "pyproject.toml": manifest["project"]["version"],
        "activity_map": match[1] if match else "missing",
    }


def main() -> int:
    versions = declared_versions()
    version = versions["VERSION"]
    if not SEMVER.fullmatch(version):
        print(f"VERSION is not a semantic version: {version}", file=sys.stderr)
        return 1
    if set(versions.values()) != {version}:
        listed = ", ".join(f"{name}={value}" for name, value in versions.items())
        print(f"Version mismatch: {listed}", file=sys.stderr)
        return 1
    print(version)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
