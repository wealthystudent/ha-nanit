"""aionanit must accept the versions Home Assistant pins, or nobody can install it."""

from __future__ import annotations

import tomllib
from pathlib import Path

import homeassistant
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[2]


def test_aionanit_accepts_home_assistants_pins() -> None:
    constraints = Path(homeassistant.__file__).with_name("package_constraints.txt").read_text()
    pins = dict(line.split("==", 1) for line in constraints.splitlines() if "==" in line)
    project = tomllib.loads((ROOT / "packages/aionanit/pyproject.toml").read_text())["project"]
    for requirement in map(Requirement, project["dependencies"]):
        pin = pins[requirement.name]
        assert requirement.specifier.contains(pin, prereleases=True), (
            f"Home Assistant pins {requirement.name}=={pin}, which {requirement} doesn't allow"
        )
