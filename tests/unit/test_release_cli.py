"""Tests for the release gates in tools/release-cli.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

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


def test_release_yaml_fails_closed_without_a_pypi_reviewer() -> None:
    workflow = (ROOT / ".github" / "workflows" / "release.yaml").read_text()
    assert 'environments/pypi"' in workflow
    assert "The pypi environment needs a required reviewer" in workflow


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
