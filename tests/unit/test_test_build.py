"""Tests for tools/test_build.py, the installable copy of unreleased code."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from awesomeversion import AwesomeVersion, AwesomeVersionStrategy

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "test_build.py"

# Import every module of the build where the real aionanit can't be found, as in
# a Home Assistant that never installed it.
IMPORT_ALL = """
import importlib, pkgutil, sys, types

class NoLibrary:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] == "aionanit":
            raise ModuleNotFoundError(name)

sys.meta_path.insert(0, NoLibrary())
# Home Assistant's camera wants libjpeg-turbo's wrapper, which dev doesn't install.
sys.modules["turbojpeg"] = types.SimpleNamespace(TurboJPEG=object)
sys.path.insert(0, sys.argv[1])
import custom_components.nanit as nanit
assert nanit.__file__.startswith(sys.argv[1]), nanit.__file__
names = [m.name for m in pkgutil.walk_packages(nanit.__path__, "custom_components.nanit.")]
for name in names:
    importlib.import_module(name)
assert "custom_components.nanit._aionanit.camera" in names
"""


def _build(out: Path, build_id: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(TOOL), str(out), build_id],
        capture_output=True,
        text=True,
        check=False,
    )


def test_a_test_build_runs_without_the_published_library(tmp_path: Path) -> None:
    components = tmp_path / "custom_components"
    result = _build(components, "pr298.g0123456")
    assert result.returncode == 0, result.stderr

    imported = subprocess.run(
        [sys.executable, "-c", IMPORT_ALL, str(tmp_path)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert imported.returncode == 0, imported.stderr

    manifest = json.loads((components / "nanit" / "manifest.json").read_text())
    assert not any("aionanit" in req for req in manifest["requirements"])
    assert any(req.startswith("protobuf") for req in manifest["requirements"])
    # Home Assistant refuses a custom integration whose version it can't parse.
    version = AwesomeVersion(manifest["version"], ensure_strategy=AwesomeVersionStrategy.SEMVER)
    assert version == "0.0.0-pr298.g0123456"


@pytest.mark.parametrize("build_id", ["", "0123", "pr298/x", "main.0123456", "a b"])
def test_an_id_home_assistant_could_not_parse_is_refused(tmp_path: Path, build_id: str) -> None:
    assert _build(tmp_path, build_id).returncode != 0
    assert not (tmp_path / "nanit").exists()
