#!/usr/bin/env python3
"""Build a copy of the integration that anyone can install to try unreleased code.

A copy of the repository can't be installed: its manifest asks PyPI for
aionanit 0.0.0, which doesn't exist. Release builds fill in the real version,
but the library on this commit isn't on PyPI yet. So a test build carries the
library inside the integration, and needs nothing published.

Usage: python tools/test_build.py <out dir> <id>
  Writes <out dir>/nanit, ready to replace config/custom_components/nanit.
  <id> ends up in the version Home Assistant shows, such as pr298.1a2b3c4.

Standard library only: it runs on a bare CI runner.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = ROOT / "custom_components" / "nanit"
LIBRARY = ROOT / "packages" / "aionanit"
BUNDLED = "_aionanit"
IMPORT_RE = re.compile(r"^(\s*(?:from|import)\s+)aionanit(?=[.\s])", re.M)
ID_RE = re.compile(r"[a-z][0-9A-Za-z]*(\.[a-z][0-9A-Za-z]*)*")


def build(out: Path, build_id: str) -> Path:
    """Write the integration with its library inside to out/nanit."""
    if not ID_RE.fullmatch(build_id):
        # Letters first keeps every part a valid semver identifier.
        raise ValueError(f"not a build id: {build_id!r}")
    target = out / "nanit"
    skip = shutil.ignore_patterns("__pycache__")
    shutil.copytree(INTEGRATION, target, ignore=skip)
    shutil.copytree(LIBRARY / "aionanit", target / BUNDLED, ignore=skip)

    for path in target.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        path.write_text(
            IMPORT_RE.sub(rf"\1custom_components.nanit.{BUNDLED}", text), encoding="utf-8"
        )

    project = tomllib.loads((LIBRARY / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    # Home Assistant always has aiohttp, at a version it pins itself.
    needs = [dep for dep in project["dependencies"] if not dep.startswith("aiohttp")]
    manifest_path = target / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    others = [req for req in manifest["requirements"] if not req.startswith("aionanit==")]
    manifest["requirements"] = sorted([*others, *needs])
    manifest["version"] = f"0.0.0-{build_id}"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return target


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    target = build(Path(argv[0]), argv[1])
    print(f"Built {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
