"""Tests for the release gates in tools/release-cli.py."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, path: Path) -> ModuleType:
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


cli = _load("release_cli", ROOT / "tools" / "release-cli.py")

RUN = {"databaseId": 7, "displayTitle": "", "status": "waiting", "url": "u", "createdAt": ""}


class Gh:
    """Fake gh and git: a run that opens its gates one after the other."""

    def __init__(self, tag: str, gates: list[str]) -> None:
        self.run = {**RUN, "displayTitle": f"Release {tag}"}
        self.gates = list(gates)
        self.approved: list[list[str]] = []
        self.reviewers: dict[str, int] = {"release-stable": 1, "pypi": 1}
        self.git_calls: list[tuple[str, ...]] = []
        self.tag = tag
        self.has_tag = True
        self.local_oid = "a" * 40
        self.remote_oid = "a" * 40
        self.fetch_ok = True
        self.log_ok = True
        self.log_output = "abc1234 feat: something"

    async def sh(self, *args: str) -> str:
        if args[:3] == ("gh", "run", "list"):
            return json.dumps([self.run])
        if args[:2] == ("gh", "api") and args[2].endswith("/pending_deployments"):
            names = self.gates[:1]
            return json.dumps([{"environment": {"id": n, "name": n}} for n in names])
        if args[:2] == ("gh", "api") and "/environments/" in args[2]:
            return str(self.reviewers[args[2].rsplit("/", 1)[-1]])
        return ""

    async def sh_ok(self, *args: str) -> bool:
        assert "-X" in args and "POST" in args
        ids = [a.split("=", 1)[1] for a in args if a.startswith("environment_ids[]=")]
        self.approved.append(ids)
        self.gates = [g for g in self.gates if g not in ids]
        return True

    async def sh_result(self, *args: str) -> tuple[bool, str]:
        self.git_calls.append(args)
        if args[:2] == ("git", "rev-parse"):
            return self.has_tag, self.local_oid if self.has_tag else ""
        if args[:2] == ("git", "ls-remote"):
            return True, f"{self.remote_oid}\trefs/tags/{self.tag}"
        if args[:2] == ("git", "fetch"):
            if self.fetch_ok:
                self.has_tag = True
            return self.fetch_ok, ""
        if args[:2] == ("git", "describe"):
            return True, "v1.1.0"
        if args[:2] == ("git", "tag"):
            return True, "v1.1.0"
        if args[:2] == ("git", "log"):
            return self.log_ok, self.log_output
        return False, ""


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> Any:
    def make(tag: str, gates: list[str], answer: bool = True) -> Gh:
        fake = Gh(tag, gates)
        monkeypatch.setattr(cli, "sh", fake.sh)
        monkeypatch.setattr(cli, "sh_ok", fake.sh_ok)
        monkeypatch.setattr(cli, "sh_result", fake.sh_result)
        monkeypatch.setattr(cli.Confirm, "ask", staticmethod(lambda *a, **k: answer))
        monkeypatch.setattr(cli.asyncio, "sleep", _no_sleep)
        return fake

    return make


async def _no_sleep(_: float) -> None:
    return None


async def test_a_beta_is_approved_at_pypi(gh: Any) -> None:
    fake = gh("v1.2.0-beta.1", ["pypi"])
    await cli._approve_gates(cli.State(repo="o/r"), "v1.2.0-beta.1")
    assert fake.approved == [["pypi"]]


async def test_a_stable_is_approved_at_both_gates_in_order(gh: Any) -> None:
    fake = gh("v1.2.0", ["release-stable", "pypi"])
    await cli._approve_gates(cli.State(repo="o/r"), "v1.2.0")
    assert fake.approved == [["release-stable"], ["pypi"]]


async def test_declining_leaves_the_gate_pending(gh: Any) -> None:
    fake = gh("v1.2.0", ["release-stable", "pypi"], answer=False)
    await cli._approve_gates(cli.State(repo="o/r"), "v1.2.0")
    assert fake.approved == []


async def test_approve_lists_a_waiting_beta(gh: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = gh("v1.2.0-beta.3", ["pypi"])
    monkeypatch.setattr(cli.Prompt, "ask", staticmethod(lambda *a, **k: "1"))
    await cli.action_approve(cli.State(repo="o/r"))
    assert fake.approved == [["pypi"]]


async def test_a_missing_reviewer_is_found(gh: Any) -> None:
    fake = gh("v1.2.0", [])
    state = cli.State(repo="o/r")
    assert await cli._has_reviewer(state, "pypi")
    fake.reviewers["pypi"] = 0
    assert not await cli._has_reviewer(state, "pypi")


def test_approve_is_offered_to_the_owner_only() -> None:
    owner = [i.action for i in cli.build_menu(cli.State(is_admin=True, on_main=True))]
    other = [i.action for i in cli.build_menu(cli.State(is_admin=False, on_main=True))]
    assert "approve" in owner
    assert "approve" not in other


GH_STUB = """#!/bin/bash
env="${2##*/}"
var="GH_${env//-/_}"
answer="${!var}"
if [ "$answer" = "missing" ]; then
  echo '{"message":"Not Found","status":"404"}'
  echo "gh: Not Found (HTTP 404)" >&2
  exit 1
fi
echo "$answer"
"""


def _resolve_release(tmp_path: Path, tag: str, **reviewers: str) -> tuple[int, str]:
    """Run release.yaml's resolve script with stubbed git and gh, as Actions does."""
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "release.yaml").read_text())
    steps = workflow["jobs"]["resolve"]["steps"]
    script = next(s["run"] for s in steps if s.get("name") == "Resolve release metadata")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(GH_STUB)
    (bin_dir / "git").write_text("#!/bin/sh\nexit 0\n")
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    (tmp_path / "run.sh").write_text(script)
    output = tmp_path / "output"
    output.touch()
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "TAG": tag,
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_OUTPUT": str(output),
        **{f"GH_{name}": value for name, value in reviewers.items()},
    }
    result = subprocess.run(
        ["bash", "-e", str(tmp_path / "run.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, result.stdout + output.read_text()


@pytest.mark.parametrize("pypi", ["missing", "0", "", "00", "-1"])
def test_release_yaml_fails_closed_without_a_pypi_reviewer(tmp_path: Path, pypi: str) -> None:
    code, out = _resolve_release(tmp_path, "v1.2.0-beta.4", pypi=pypi)
    assert code == 1
    assert "The pypi environment needs a required reviewer" in out
    assert "tag=" not in out


def test_release_yaml_fails_closed_without_a_release_stable_reviewer(tmp_path: Path) -> None:
    code, out = _resolve_release(tmp_path, "v1.2.0", pypi="1", release_stable="missing")
    assert code == 1
    assert "The release-stable environment needs a required reviewer" in out
    assert "tag=" not in out


def test_release_yaml_resolves_when_both_gates_have_reviewers(tmp_path: Path) -> None:
    code, out = _resolve_release(tmp_path, "v1.2.0", pypi="1", release_stable="2")
    assert code == 0, out
    assert "tag=v1.2.0" in out
    assert "is_stable=true" in out


async def test_show_contents_fetches_missing_tag_and_reports_truncation(
    gh: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = gh("v1.2.0-beta.4", [])
    fake.has_tag = False
    fake.log_output = "\n".join(f"{i:07x} commit {i}" for i in range(31))
    await cli._show_contents("v1.2.0-beta.4")
    assert ("git", "fetch", "origin", "tag", "v1.2.0-beta.4", "--quiet") in fake.git_calls
    out = capsys.readouterr().out
    assert "truncated to 30 commits" in out
    assert "(nothing new)" not in out


async def test_show_contents_reports_git_failure_instead_of_nothing_new(
    gh: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = gh("v1.2.0-beta.4", [])
    fake.has_tag = False
    fake.fetch_ok = False
    await cli._show_contents("v1.2.0-beta.4")
    out = capsys.readouterr().out
    assert "Could not fetch tag v1.2.0-beta.4" in out
    assert "(nothing new)" not in out


async def test_show_contents_stops_when_the_tag_moved_on_origin(
    gh: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = gh("v1.2.0-beta.4", [])
    fake.remote_oid = "b" * 40
    await cli._show_contents("v1.2.0-beta.4")
    out = capsys.readouterr().out
    assert "not the one on origin" in out
    assert not any(call[:2] == ("git", "log") for call in fake.git_calls)


async def test_a_moved_tag_is_never_approved(gh: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = gh("v1.2.0-beta.3", ["pypi"])
    fake.remote_oid = "b" * 40
    await cli._approve_gates(cli.State(repo="o/r"), "v1.2.0-beta.3")
    monkeypatch.setattr(cli.Prompt, "ask", staticmethod(lambda *a, **k: "1"))
    await cli.action_approve(cli.State(repo="o/r"))
    assert fake.approved == []


async def test_show_contents_counts_from_the_previous_stable_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

    git("init", "-q", "-b", "main")
    for subject, tag in (
        ("one", "v1.13.0"),
        ("two", "v1.14.0-beta.3"),
        ("three", "v1.14.0-beta.4"),
        ("four", "v1.14.1"),
    ):
        git(
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            subject,
        )
        git("tag", tag)
    git("remote", "add", "origin", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert await cli._show_contents("v1.14.0-beta.4")
    out = capsys.readouterr().out
    assert "since v1.13.0" in out
    assert "three" in out and "two" in out
    assert "four" not in out


async def test_commit_subjects_are_shown_as_text(
    gh: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = gh("v1.2.0-beta.4", [])
    fake.log_output = "abc1234 fix: handle [/] and [bold]x[/bold]"
    assert await cli._show_contents("v1.2.0-beta.4")
    assert "[/] and [bold]x[/bold]" in capsys.readouterr().out


async def test_approving_a_waiting_stable_then_waits_only_for_pypi(
    gh: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = gh("v1.2.0", ["release-stable", "pypi"])
    monkeypatch.setattr(cli.Prompt, "ask", staticmethod(lambda *a, **k: "1"))
    await cli.action_approve(cli.State(repo="o/r"))
    assert fake.approved == [["release-stable"], ["pypi"]]
    assert "Gate not reached" not in capsys.readouterr().out
