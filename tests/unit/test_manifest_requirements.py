"""Every package the integration imports gets installed by someone.

Home Assistant installs what manifest.json lists, what aionanit needs, its own
requirements, and those of the integrations ours depends on, each with what
they in turn require. A package outside all of those only works where
something else happened to install it.

It checks against the Home Assistant the tests run on, not the oldest one
hacs.json allows, and counts imports under TYPE_CHECKING too where the
package is installed.
"""

from __future__ import annotations

import ast
import importlib.metadata
import importlib.util
import json
import sys
import tomllib
from pathlib import Path

import homeassistant
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[2]
INTEGRATION = ROOT / "custom_components" / "nanit"


def _imported_packages() -> set[str]:
    packages: set[str] = set()
    for path in INTEGRATION.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        # Imports only the type checker sees count where the package is
        # installed: Home Assistant before 2026.9 has no probatio at all.
        typing_only = {
            id(node)
            for block in ast.walk(tree)
            if isinstance(block, ast.If) and ast.unparse(block.test) == "TYPE_CHECKING"
            for stmt in block.body
            for node in ast.walk(stmt)
        }
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            if id(node) in typing_only:
                names = [n for n in names if importlib.util.find_spec(n.split(".")[0])]
            packages.update(names)
    own = {"homeassistant", "custom_components", "aionanit", "__future__"}
    return {
        p
        for p in packages
        if p.split(".")[0] not in sys.stdlib_module_names and p.split(".")[0] not in own
    }


def _distributions(module: str) -> set[str]:
    """The installed distributions that provide a module, by its own top level."""
    top = module.split(".")[0]
    names = importlib.metadata.packages_distributions().get(top, [])
    if len(names) > 1:  # a namespace package such as google: ask the module itself
        spec = importlib.util.find_spec(module)
        origin = Path(spec.origin).resolve() if spec and spec.origin else None
        names = [
            n
            for n in names
            if origin
            and any(
                Path(str(f.locate())).resolve() == origin
                for f in importlib.metadata.distribution(n).files or []
            )
        ] or names
    return {canonicalize_name(n) for n in names}


def _requirements(requirements: list[str]) -> set[str]:
    names = set()
    for text in requirements:
        requirement = Requirement(text)
        if requirement.marker is None or requirement.marker.evaluate({"extra": ""}):
            names.add(canonicalize_name(requirement.name))
    return names


def _installed_for_us() -> set[str]:
    manifest = json.loads((INTEGRATION / "manifest.json").read_text(encoding="utf-8"))
    names = _requirements(manifest["requirements"])
    # aionanit's own pyproject, since CI's Home Assistant legs only put it on the path.
    aionanit = tomllib.loads((ROOT / "packages" / "aionanit" / "pyproject.toml").read_text())
    names |= _requirements(aionanit["project"]["dependencies"])
    names |= _requirements(importlib.metadata.requires("homeassistant") or [])
    components = Path(homeassistant.__file__).parent / "components"
    for domain in manifest["dependencies"] + manifest.get("after_dependencies", []):
        theirs = json.loads((components / domain / "manifest.json").read_text(encoding="utf-8"))
        names |= _requirements(theirs.get("requirements", []))
    # And what those require, as installed here.
    todo = list(names)
    while todo:
        try:
            requires = importlib.metadata.requires(todo.pop()) or []
        except importlib.metadata.PackageNotFoundError:
            continue
        for name in _requirements(requires) - names:
            names.add(name)
            todo.append(name)
    return names


def test_every_imported_package_is_installed_by_a_requirement() -> None:
    installed = _installed_for_us()
    missing = sorted(
        module for module in _imported_packages() if not _distributions(module) & installed
    )
    assert missing == [], f"nothing installs these imports, add them to manifest.json: {missing}"
