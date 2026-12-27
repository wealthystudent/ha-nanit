"""Tests for the release gates in tools/release-cli.py."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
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


async def test_a_stable_is_approved_at_both_gates_in_order(gh: Any) -> None:
    fake = gh("v1.2.0", ["release-stable", "pypi"])
    await cli._approve_gates(cli.State(repo="o/r"), "v1.2.0")
    assert fake.approved == [["release-stable"], ["pypi"]]


async def test_declining_leaves_the_gate_pending(gh: Any) -> None:
    fake = gh("v1.2.0", ["release-stable", "pypi"], answer=False)
    await cli._approve_gates(cli.State(repo="o/r"), "v1.2.0")
    assert fake.approved == []


async def test_a_beta_is_approved_at_its_own_gate_only(gh: Any) -> None:
    fake = gh("v1.2.0-beta.1", ["pypi-beta"])
    await cli._approve_gates(cli.State(repo="o/r"), "v1.2.0-beta.1")
    assert fake.approved == [["pypi-beta"]]


async def test_approve_lists_a_waiting_release(gh: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = gh("v1.2.0", ["pypi"])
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
if [[ "$2" == */releases/tags/* ]]; then
  if [ -n "$GH_RELEASE" ]; then echo "$GH_RELEASE"; exit 0; fi
  echo "gh: ${GH_RELEASE_ERROR:-Not Found (HTTP 404)}" >&2
  exit 1
fi
env="${2##*/}"
var="GH_${env//-/_}"
if [[ "$*" == *deployment_branch_policy* ]]; then var="${var}_limited"; fi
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
    (bin_dir / "git").write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "rev-parse" ]; then echo 0123456789abcdef0123456789abcdef01234567; fi\n'
        "exit 0\n"
    )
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
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, result.stdout + output.read_text()


def _bot_release(**changes: Any) -> dict[str, Any]:
    """A published release as release.yaml makes it, with some fields changed."""
    bot = {"login": "github-actions[bot]"}
    return {
        "author": bot,
        "draft": False,
        "immutable": True,
        "assets": [{"name": "nanit.zip", "uploader": bot}],
        **changes,
    }


def test_release_yaml_resolves_when_its_own_release_exists(tmp_path: Path) -> None:
    release = json.dumps(_bot_release(immutable=False))
    code, out = _resolve_release(
        tmp_path, "v1.2.0-beta.4", pypi_beta="2", pypi_beta_limited="true", RELEASE=release
    )
    assert code == 0, out
    assert "tag=v1.2.0-beta.4" in out


@pytest.mark.parametrize(
    "changes",
    [
        {"author": {"login": "collaborator"}},
        {"assets": [{"name": "nanit.zip", "uploader": {"login": "collaborator"}}]},
        {"assets": []},
    ],
)
def test_release_yaml_refuses_a_handmade_release_before_any_approval(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    release = json.dumps(_bot_release(**changes))
    code, out = _resolve_release(
        tmp_path, "v1.2.0-beta.4", pypi_beta="2", pypi_beta_limited="true", RELEASE=release
    )
    assert code == 1
    assert "was not published by this workflow" in out
    assert "tag=" not in out


def test_release_yaml_stops_when_it_cannot_check_for_a_release(tmp_path: Path) -> None:
    code, out = _resolve_release(
        tmp_path,
        "v1.2.0-beta.4",
        pypi_beta="2",
        pypi_beta_limited="true",
        RELEASE_ERROR="Server Error 404 (HTTP 502)",
    )
    assert code == 1
    assert "Could not check for an existing release" in out
    assert "tag=" not in out


def test_release_yaml_tests_and_builds_the_resolved_commit() -> None:
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "release.yaml").read_text())["jobs"]
    sha = "${{ needs.resolve.outputs.sha }}"
    assert jobs["ci-gate"]["with"]["ref"] == sha
    checkout = next(s for s in jobs["build"]["steps"] if "checkout" in s.get("uses", ""))
    assert checkout["with"]["ref"] == sha


@pytest.mark.parametrize("pypi", ["missing", "0", "", "00", "-1"])
def test_release_yaml_fails_closed_without_a_pypi_reviewer(tmp_path: Path, pypi: str) -> None:
    code, out = _resolve_release(tmp_path, "v1.2.0", pypi=pypi, release_stable="1")
    assert code == 1
    assert "The pypi environment needs a required reviewer" in out
    assert "tag=" not in out


@pytest.mark.parametrize(
    ("reviewers", "limited"), [("missing", "missing"), ("0", "true"), ("", "true"), ("2", "false")]
)
def test_release_yaml_refuses_a_beta_without_its_gate(
    tmp_path: Path, reviewers: str, limited: str
) -> None:
    code, out = _resolve_release(
        tmp_path, "v1.2.0-beta.4", pypi="1", pypi_beta=reviewers, pypi_beta_limited=limited
    )
    assert code == 1
    assert "The pypi-beta environment needs a required reviewer and a limit to main" in out
    assert "tag=" not in out


def test_release_yaml_publishes_a_beta_from_its_own_environment(tmp_path: Path) -> None:
    code, out = _resolve_release(tmp_path, "v1.2.0-beta.4", pypi_beta="2", pypi_beta_limited="true")
    assert code == 0, out
    assert "is_stable=false" in out
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "release.yaml").read_text())["jobs"]
    assert jobs["publish-pypi"]["environment"]["name"] == (
        "${{ needs.resolve.outputs.is_stable == 'true' && 'pypi' || 'pypi-beta' }}"
    )


def test_release_yaml_fails_closed_without_a_release_stable_reviewer(tmp_path: Path) -> None:
    code, out = _resolve_release(tmp_path, "v1.2.0", pypi="1", release_stable="missing")
    assert code == 1
    assert "The release-stable environment needs a required reviewer" in out
    assert "tag=" not in out


def test_release_yaml_resolves_when_both_gates_have_reviewers(tmp_path: Path) -> None:
    code, out = _resolve_release(tmp_path, "v1.2.0", pypi="1", release_stable="2")
    assert code == 0, out
    assert "tag=v1.2.0" in out
    assert "sha=0123456789abcdef0123456789abcdef01234567" in out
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


def _run_github_release_step(
    tmp_path: Path,
    *,
    tag_status: int,
    tag_http_code: int = 200,
    tag_body: str = "",
    tag_stderr: str = "",
    drafts_list: list[dict[str, Any]] | None = None,
    drafts_status: int = 0,
    is_stable: str = "false",
    tag: str = "v1.15.0-beta.24",
) -> tuple[int, str, list[str]]:
    """Run release.yaml's Create or update release step with a stubbed gh."""
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "release.yaml").read_text())
    steps = workflow["jobs"]["github-release"]["steps"]
    script = next(s["run"] for s in steps if s.get("name") == "Create or update release")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls_file = tmp_path / "gh_calls.txt"
    calls_file.write_text("")
    tag_resp = tmp_path / "tag_resp.txt"
    tag_resp.write_text(
        f"HTTP/2.0 {tag_http_code}\r\nContent-Type: application/json\r\n\r\n{tag_body}\n"
    )
    tag_err = tmp_path / "tag_err.txt"
    tag_err.write_text(tag_stderr)
    drafts_file = tmp_path / "drafts.json"
    drafts_file.write_text(json.dumps(drafts_list if drafts_list is not None else []))
    (bin_dir / "gh").write_text(
        "#!/bin/bash\n"
        f'echo "$*" >> "{calls_file}"\n'
        'if [ "$1" = "api" ] && [ "$2" = "--include" ]; then\n'
        f'  cat "{tag_resp}"\n'
        f'  cat "{tag_err}" >&2\n'
        f"  exit {tag_status}\n"
        "fi\n"
        'if [ "$1" = "api" ] && [ "$2" = "--paginate" ]; then\n'
        f'  cat "{drafts_file}"\n'
        f"  exit {drafts_status}\n"
        "fi\n"
        "exit 0\n"
    )
    (bin_dir / "gh").chmod(0o755)
    (tmp_path / "run.sh").write_text(script)
    (tmp_path / "notes.md").write_text("notes\n")
    (tmp_path / "nanit.zip").write_bytes(b"zip")
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "TAG": tag,
        "IS_STABLE": is_stable,
        "GITHUB_REPOSITORY": "o/r",
    }
    res = subprocess.run(
        ["bash", "-e", str(tmp_path / "run.sh")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    calls = [line for line in calls_file.read_text().splitlines() if line]
    return res.returncode, res.stdout + res.stderr, calls


@pytest.mark.parametrize("immutable", [True, False])
def test_release_yaml_tripwire_allows_official_refresh(tmp_path: Path, immutable: bool) -> None:
    payload = json.dumps(_bot_release(immutable=immutable))
    code, out, calls = _run_github_release_step(
        tmp_path, tag_status=0, tag_http_code=200, tag_body=payload
    )
    assert code == 0, out
    assert any(c.startswith("release edit v1.15.0-beta.24") for c in calls)


def test_release_yaml_tripwire_recovers_and_publishes_bot_draft(tmp_path: Path) -> None:
    draft = {
        "id": 4242,
        "tag_name": "v1.15.0-beta.24",
        "author": {"login": "github-actions[bot]"},
        "draft": True,
        "immutable": False,
        "assets": [{"id": 99, "name": "nanit.zip", "uploader": {"login": "github-actions[bot]"}}],
    }
    code, out, calls = _run_github_release_step(
        tmp_path,
        tag_status=1,
        tag_http_code=404,
        tag_body='{"message":"Not Found"}',
        tag_stderr="gh: Not Found (HTTP 404)\n",
        drafts_list=[draft],
    )
    assert code == 0, out
    assert any("-X DELETE repos/o/r/releases/assets/99" in c for c in calls)
    assert any(
        "https://uploads.github.com/repos/o/r/releases/4242/assets?name=nanit.zip" in c
        for c in calls
    )
    assert any(
        "-X PATCH repos/o/r/releases/4242 -F draft=false -F prerelease=true" in c for c in calls
    )


def test_release_yaml_publishes_a_stable_as_the_latest_release(tmp_path: Path) -> None:
    draft_dir = tmp_path / "draft"
    draft_dir.mkdir()
    draft = {**_bot_release(draft=True, assets=[]), "id": 7, "tag_name": "v1.15.0"}
    code, out, calls = _run_github_release_step(
        draft_dir,
        tag_status=1,
        tag_http_code=404,
        drafts_list=[draft],
        is_stable="true",
        tag="v1.15.0",
    )
    assert code == 0, out
    patch = next(c for c in calls if "-X PATCH" in c)
    assert "-F prerelease=false" in patch
    assert "make_latest=true" in patch

    new_dir = tmp_path / "new"
    new_dir.mkdir()
    code, out, calls = _run_github_release_step(
        new_dir, tag_status=1, tag_http_code=404, is_stable="true", tag="v1.15.0"
    )
    assert code == 0, out
    create = next(c for c in calls if c.startswith("release create v1.15.0"))
    assert "--latest" in create
    assert "--prerelease" not in create


def test_release_yaml_tripwire_rejects_rogue_draft_unexpected_asset_and_partial_page(
    tmp_path: Path,
) -> None:
    d_rogue = tmp_path / "rogue"
    d_rogue.mkdir()
    draft = {
        "id": 4242,
        "tag_name": "v1.15.0-beta.24",
        "author": {"login": "collaborator"},
        "draft": True,
        "immutable": False,
        "assets": [],
    }
    code, out, calls = _run_github_release_step(
        d_rogue,
        tag_status=1,
        tag_http_code=404,
        tag_stderr="gh: Not Found (HTTP 404)\n",
        drafts_list=[draft],
    )
    assert code == 1
    assert "refusing to publish" in out
    assert not any("-X PATCH" in c for c in calls)

    d_extra = tmp_path / "extra_asset"
    d_extra.mkdir()
    draft_extra = {
        "id": 4243,
        "tag_name": "v1.15.0-beta.24",
        "author": {"login": "github-actions[bot]"},
        "draft": True,
        "immutable": False,
        "assets": [
            {"id": 1, "name": "nanit.zip", "uploader": {"login": "github-actions[bot]"}},
            {"id": 2, "name": "extra.bin", "uploader": {"login": "github-actions[bot]"}},
        ],
    }
    code, out, calls = _run_github_release_step(
        d_extra,
        tag_status=1,
        tag_http_code=404,
        tag_stderr="gh: Not Found (HTTP 404)\n",
        drafts_list=[draft_extra],
    )
    assert code == 1
    assert "refusing to publish" in out
    assert not any("-X PATCH" in c for c in calls)

    d_page = tmp_path / "page_fail"
    d_page.mkdir()
    code, _, calls = _run_github_release_step(
        d_page,
        tag_status=1,
        tag_http_code=404,
        tag_stderr="gh: Not Found (HTTP 404)\n",
        drafts_list=[],
        drafts_status=1,
    )
    assert code == 1
    assert not any(c.startswith("release create") for c in calls)
    assert not any("-X PATCH" in c for c in calls)


def test_release_yaml_tripwire_creates_on_404_and_fails_on_500(tmp_path: Path) -> None:
    d404 = tmp_path / "not_found"
    d404.mkdir()
    code, out, calls = _run_github_release_step(
        d404,
        tag_status=1,
        tag_http_code=404,
        tag_body='{"message":"Not Found","status":"404"}',
        tag_stderr="gh: Not Found (HTTP 404)\n",
    )
    assert code == 0, out
    assert any(c.startswith("release create v1.15.0-beta.24") for c in calls)

    d500 = tmp_path / "server_err"
    d500.mkdir()
    code, out, calls = _run_github_release_step(
        d500,
        tag_status=1,
        tag_http_code=500,
        tag_stderr="gh: Internal Server Error request 40499 (HTTP 500)\n",
    )
    assert code == 1
    assert not any(c.startswith("release create") for c in calls)


@pytest.mark.parametrize(
    "bad_release",
    [
        {
            "author": {"login": "collaborator"},
            "draft": False,
            "immutable": True,
            "assets": [{"name": "nanit.zip", "uploader": {"login": "github-actions[bot]"}}],
        },
        {
            "author": {"login": "github-actions[bot]"},
            "draft": False,
            "immutable": True,
            "assets": [{"name": "nanit.zip", "uploader": {"login": "collaborator"}}],
        },
        {
            "author": {"login": "github-actions[bot]"},
            "draft": False,
            "immutable": True,
            "assets": [],
        },
    ],
)
def test_release_yaml_tripwire_rejects_rogue_release(
    tmp_path: Path, bad_release: dict[str, Any]
) -> None:
    code, out, calls = _run_github_release_step(
        tmp_path, tag_status=0, tag_http_code=200, tag_body=json.dumps(bad_release)
    )
    assert code == 1
    assert "refusing to edit" in out
    assert not any(c.startswith("release edit") for c in calls)


async def test_verify_official_beta_and_gather_state_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good = {
        "tag_name": "v1.15.0-beta.23",
        "draft": False,
        "prerelease": True,
        "published_at": "2026-12-16T18:37:13Z",
        "immutable": True,
        "author": {"login": "github-actions[bot]"},
        "assets": [{"name": "nanit.zip", "uploader": {"login": "github-actions[bot]"}}],
    }
    ok_runs = {
        "workflow_runs": [
            {
                "event": "workflow_dispatch",
                "head_branch": "main",
                "status": "completed",
                "conclusion": "success",
                "display_title": "Release v1.15.0-beta.23",
                "created_at": "2026-12-16T18:30:00Z",
            }
        ]
    }

    async def fake_sh_good(*args: str) -> str:
        if "/runs?" in (args[2] if len(args) > 2 else ""):
            return json.dumps(ok_runs)
        return json.dumps(good)

    monkeypatch.setattr(cli, "sh", fake_sh_good)
    ok, _ = await cli._verify_official_beta(cli.State(repo="o/r"), "v1.15.0-beta.23")
    assert ok

    # Missing matching successful release.yaml run must fail even if release metadata looks bot-authored
    async def fake_sh_no_run(*args: str) -> str:
        if "/runs?" in (args[2] if len(args) > 2 else ""):
            return json.dumps({"workflow_runs": []})
        return json.dumps(good)

    monkeypatch.setattr(cli, "sh", fake_sh_no_run)
    ok, reason = await cli._verify_official_beta(cli.State(repo="o/r"), "v1.15.0-beta.23")
    assert not ok and "release.yaml" in reason

    for bad in (
        {**good, "author": {"login": "someone"}},
        {**good, "immutable": False},
        {**good, "published_at": "2026-12-08T10:11:57Z", "immutable": False},
        {**good, "prerelease": False},
        {**good, "assets": [{"name": "nanit.zip", "uploader": {"login": "someone"}}]},
    ):

        async def fake_sh_bad(*args: str, payload: dict[str, Any] = bad) -> str:
            if "/runs?" in (args[2] if len(args) > 2 else ""):
                return json.dumps(ok_runs)
            return json.dumps(payload)

        monkeypatch.setattr(cli, "sh", fake_sh_bad)
        ok, _ = await cli._verify_official_beta(cli.State(repo="o/r"), "v1.15.0-beta.23")
        assert not ok

    # Rogue newest beta (beta.24) must NOT hide an eligible older official beta (beta.23) in gather_state
    rogue_24 = {**good, "tag_name": "v1.15.0-beta.24", "author": {"login": "someone"}}

    async def fake_gather_sh(*args: str) -> str:
        if args[:2] == ("git", "branch"):
            return "main"
        if args[:2] == ("git", "rev-list"):
            return "0"
        if args[:2] == ("git", "for-each-ref"):
            return "v1.14.2 2026-12-14\nv1.15.0-beta.23 2026-12-16\nv1.15.0-beta.24 2026-12-18"
        if args[:2] == ("gh", "api") and "/releases?" in args[2]:
            return json.dumps([rogue_24, good])
        if args[:2] == ("gh", "api") and "/runs?" in args[2]:
            return json.dumps(ok_runs)
        if args[:2] == ("gh", "repo"):
            return json.dumps({"nameWithOwner": "o/r", "viewerPermission": "ADMIN"})
        return ""

    monkeypatch.setattr(cli, "sh", fake_gather_sh)
    st = await cli.fetch_state()
    assert "1.15.0" in st.promotable_versions
    assert st.promotable_versions["1.15.0"].tag == "v1.15.0-beta.23"
    # The rogue beta is published all the same, so it is shown as that, with the reason.
    rogue = next(b for b in st.betas if b.tag == "v1.15.0-beta.24")
    assert rogue.released
    assert "someone" in rogue.unverified
    assert st.unreleased_betas == []


def _beta(num: int, days_old: int, version: str = "1.2.0", unverified: str = "") -> Any:
    out = datetime.now(UTC).date() - timedelta(days=days_old)
    tag = f"v{version}-beta.{num}"
    return cli.BetaInfo(tag, version, num, out.isoformat(), released=True, unverified=unverified)


@pytest.mark.parametrize(
    ("ages", "offered"),
    [
        ({1: 12, 2: 6, 3: 1}, ["beta.2", "beta.3"]),  # a newer beta doesn't replace a ready one
        ({1: 6, 2: 5}, ["beta.2"]),
        ({1: 3, 2: 1}, ["beta.2"]),  # none ready: only the newest
    ],
)
def test_a_beta_that_has_soaked_stays_a_candidate(ages: dict[int, int], offered: list[str]) -> None:
    state = cli.State(betas=[_beta(num, age) for num, age in ages.items()])
    assert [b.tag.split("-")[1] for b in state.candidates] == offered


def test_an_unverified_beta_is_never_a_candidate() -> None:
    state = cli.State(betas=[_beta(1, 8), _beta(2, 7, unverified="made by hand")])
    assert [b.tag for b in state.candidates] == ["v1.2.0-beta.1"]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": "/dev/null", "HOME": str(repo)},
    ).stdout.strip()


# Every PR's label, by number. PR 1 is in the stable, 2 to 4 came after it.
BETA_LABELS = {1: "release:minor", 2: "release:minor", 3: "", 4: "release:patch"}


@pytest.fixture
def beta_repo(tmp_path: Path) -> dict[str, str]:
    """A main with a stable, a beta and two later merges; returns each PR's commit."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    commits = {}
    for number in BETA_LABELS:
        _git(repo, "commit", "-q", "--allow-empty", "-m", f"fix: change (#{number})")
        commits[str(number)] = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", "v1.4.0", commits["1"])
    _git(repo, "tag", "v1.5.0-beta.9", commits["2"])
    _git(repo, "update-ref", "refs/remotes/origin/main", "main")
    _git(repo, "checkout", "-q", "-b", "side", commits["2"])
    _git(repo, "commit", "-q", "--allow-empty", "-m", "fix: not merged (#9)")
    commits["side"] = _git(repo, "rev-parse", "HEAD")
    return {"repo": str(repo), **commits}


def _next_beta(
    tmp_path: Path,
    beta_repo: dict[str, str],
    commit: str,
    published: str = "v1.4.0 v1.5.0-beta.9",
    runs: tuple[tuple[str, str], ...] = (),
) -> tuple[int, str]:
    """Run auto-beta.yaml's version step on the repo with a stubbed gh."""
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "auto-beta.yaml").read_text())
    steps = workflow["jobs"]["beta-release"]["steps"]
    script = next(s["run"] for s in steps if s.get("id") == "version")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cases = "".join(f"{n}) echo '[\"{label}\"]' ;;\n" for n, label in BETA_LABELS.items())
    cases += f"repos/o/r/releases*) printf '%s\\n' {published} ;;\n"
    listed = {"workflow_runs": [{"display_title": t, "status": st} for t, st in runs]}
    (tmp_path / "runs.json").write_text(json.dumps(listed))
    (bin_dir / "gh").write_text(
        "#!/bin/bash\n"
        'if [[ "$2" == repos/o/r/actions/workflows/release.yaml/runs* ]]; then\n'
        f'  exec jq -r "$4" "{tmp_path}/runs.json"\n'
        "fi\n"
        f'case "$3" in\n{cases}*) exit 1 ;;\nesac\n'
    )
    (bin_dir / "gh").chmod(0o755)
    output = tmp_path / "output"
    output.touch()
    result = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=beta_repo["repo"],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "GITHUB_OUTPUT": str(output),
            "GITHUB_REPOSITORY": "o/r",
            "COMMIT": commit,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, result.stdout + result.stderr + output.read_text()


def test_the_next_beta_is_the_reviewed_commit(tmp_path: Path, beta_repo: dict[str, str]) -> None:
    code, out = _next_beta(tmp_path, beta_repo, beta_repo["4"])
    assert code == 0, out
    # Only a patch since the last beta, but the train already holds a feature.
    assert "tag=v1.5.0-beta.10\n" in out
    assert f"sha={beta_repo['4']}\n" in out


def test_a_stable_from_an_older_beta_starts_the_next_train(
    tmp_path: Path, beta_repo: dict[str, str]
) -> None:
    _git(Path(beta_repo["repo"]), "tag", "v1.5.0", beta_repo["2"])
    published = "v1.4.0 v1.5.0-beta.9 v1.5.0"
    code, out = _next_beta(tmp_path, beta_repo, beta_repo["4"], published)
    assert code == 0, out
    assert "tag=v1.5.1-beta.1\n" in out


@pytest.mark.parametrize(
    ("commit", "why"),
    [
        ("1", "is older than v1.5.0-beta.9"),
        ("2", "nothing to ship"),
        ("3", "nothing to ship"),
        ("side", "is not on main"),
        ("main", "is not a full commit SHA"),
    ],
)
def test_no_beta_without_something_new_from_main(
    tmp_path: Path, beta_repo: dict[str, str], commit: str, why: str
) -> None:
    code, out = _next_beta(tmp_path, beta_repo, beta_repo.get(commit, commit))
    assert code == 1
    assert why in out
    assert "tag=" not in out


def test_a_tag_that_was_never_published_hides_no_changes(
    tmp_path: Path, beta_repo: dict[str, str]
) -> None:
    # The tag took PR 4 with it, but its release was rejected.
    _git(Path(beta_repo["repo"]), "tag", "v1.5.0-beta.10", beta_repo["4"])
    code, out = _next_beta(tmp_path, beta_repo, beta_repo["4"])
    assert code == 0, out
    assert "tag=v1.5.0-beta.11\n" in out


def test_a_beta_follows_a_stable_made_from_an_older_one(
    tmp_path: Path, beta_repo: dict[str, str]
) -> None:
    # Beta users have beta.10 with PR 4, and are now offered a stable without it.
    repo = Path(beta_repo["repo"])
    _git(repo, "tag", "v1.5.0-beta.10", beta_repo["4"])
    published = "v1.4.0 v1.5.0-beta.9 v1.5.0-beta.10"
    code, out = _next_beta(tmp_path, beta_repo, beta_repo["4"], published)
    assert code == 1, "the stable doesn't contain beta.10 yet, but beta.10 is the higher version"
    assert "nothing to ship" in out

    _git(repo, "tag", "v1.5.0", beta_repo["2"])
    after = tmp_path / "after"
    after.mkdir()
    code, out = _next_beta(after, beta_repo, beta_repo["4"], published + " v1.5.0")
    assert code == 0, out
    assert "tag=v1.5.1-beta.1\n" in out


def test_no_beta_for_a_stable_made_from_the_newest_one(
    tmp_path: Path, beta_repo: dict[str, str]
) -> None:
    repo = Path(beta_repo["repo"])
    _git(repo, "tag", "v1.5.0-beta.10", beta_repo["4"])
    _git(repo, "tag", "-a", "-m", "v1.5.0", "v1.5.0", beta_repo["4"])
    published = "v1.4.0 v1.5.0-beta.10 v1.5.0"
    code, out = _next_beta(tmp_path, beta_repo, beta_repo["4"], published)
    assert code == 1
    assert "nothing to ship" in out


@pytest.mark.parametrize("status", ["queued", "in_progress", "waiting"])
def test_no_second_beta_while_one_is_under_way(
    tmp_path: Path, beta_repo: dict[str, str], status: str
) -> None:
    runs = (("Release v1.5.0-beta.10", status), ("Release v1.5.0-beta.9", "completed"))
    code, out = _next_beta(tmp_path, beta_repo, beta_repo["4"], runs=runs)
    assert code == 1
    assert "waiting for approval: Release v1.5.0-beta.10." in out
    assert "tag=" not in out


def test_a_finished_beta_or_a_waiting_stable_holds_nothing_back(
    tmp_path: Path, beta_repo: dict[str, str]
) -> None:
    runs = (("Release v1.5.0-beta.9", "completed"), ("Release v1.4.0", "waiting"))
    code, out = _next_beta(tmp_path, beta_repo, beta_repo["4"], runs=runs)
    assert code == 0, out


def test_the_beta_is_the_commit_that_was_asked_for(tmp_path: Path) -> None:
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "auto-beta.yaml").read_text())
    steps = {s.get("name"): s for s in workflow["jobs"]["beta-release"]["steps"]}
    # The reviewed commit goes in, and what the version step checked gets the tag.
    assert steps["Compute the next beta"]["env"]["COMMIT"] == "${{ inputs.commit || github.sha }}"
    tag_step = steps["Tag the commit"]
    assert tag_step["env"]["SHA"] == "${{ steps.version.outputs.sha }}"
    assert tag_step["env"]["TAG"] == "${{ steps.version.outputs.tag }}"
    (tmp_path / "gh").write_text(f'#!/bin/bash\necho "$*" > "{tmp_path}/call"\n')
    (tmp_path / "gh").chmod(0o755)
    subprocess.run(
        ["bash", "-e", "-c", tag_step["run"]],
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "GITHUB_REPOSITORY": "o/r",
            "TAG": "v1.5.0-beta.10",
            "SHA": "a" * 40,
            "GITHUB_SHA": "b" * 40,
        },
        check=True,
    )
    assert (tmp_path / "call").read_text().split() == [
        "api", "repos/o/r/git/refs", "-f", "ref=refs/tags/v1.5.0-beta.10", "-f", f"sha={'a' * 40}",
    ]  # fmt: skip


def test_a_merge_does_not_start_a_beta() -> None:
    text = (ROOT / ".github" / "workflows" / "auto-beta.yaml").read_text()
    # YAML 1.1 reads the key `on` as true.
    assert set(yaml.safe_load(text)[True]) == {"workflow_dispatch"}


async def test_an_unreadable_run_list_leaves_a_beta_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = _bot_release(tag_name="v1.2.0-beta.1", prerelease=True, published_at="2026-12-16")

    async def fake_sh(*args: str) -> str:
        return "" if "/runs?" in args[2] else json.dumps(release)

    monkeypatch.setattr(cli, "sh", fake_sh)
    ok, reason = await cli._verify_official_beta(cli.State(repo="o/r"), "v1.2.0-beta.1")
    assert not ok
    assert "could not verify" in reason


@pytest.mark.parametrize(
    ("remote", "verified", "tagged"),
    [("a" * 40, True, True), ("b" * 40, True, False), ("", True, False), ("a" * 40, False, False)],
)
async def test_stable_signs_only_the_published_commit_of_a_verified_beta(
    monkeypatch: pytest.MonkeyPatch, remote: str, verified: bool, tagged: bool
) -> None:
    ran: list[tuple[str, ...]] = []

    async def fake_sh(*args: str) -> str:
        if args[:2] == ("git", "rev-list"):
            return "a" * 40
        if args[:2] == ("git", "ls-remote"):
            return f"{remote}\trefs/tags/v1.2.0-beta.1" if remote else ""
        return "1"

    async def fake_sh_ok(*args: str) -> bool:
        ran.append(args)
        return True

    async def fake_verify(*_: Any) -> tuple[bool, str]:
        return verified, "" if verified else "made by hand"

    async def fake_step(*_: Any) -> bool:
        return True

    monkeypatch.setattr(cli, "sh", fake_sh)
    monkeypatch.setattr(cli, "sh_ok", fake_sh_ok)
    monkeypatch.setattr(cli, "_verify_official_beta", fake_verify)
    monkeypatch.setattr(cli, "_dispatch", fake_step)
    monkeypatch.setattr(cli, "_approve_gates", fake_step)
    monkeypatch.setattr(cli.Prompt, "ask", staticmethod(lambda *a, **k: "1"))
    monkeypatch.setattr(cli.Confirm, "ask", staticmethod(lambda *a, **k: True))
    beta = cli.BetaInfo("v1.2.0-beta.1", "1.2.0", 1, "2026-12-16", released=True)
    await cli.action_release_stable(cli.State(repo="o/r", betas=[beta]))
    assert any(args[:2] == ("git", "tag") for args in ran) is tagged


def test_pr_yaml_security_scan_fails_closed_without_base_scanner(tmp_path: Path) -> None:
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "pr.yaml").read_text())
    steps = workflow["jobs"]["security"]["steps"]
    script = next(s["run"] for s in steps if s.get("name") == "Scan")
    (tmp_path / "pr" / "tools").mkdir(parents=True)
    marker = tmp_path / "ran_pr_scanner"
    (tmp_path / "pr" / "tools" / "security_scan.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('pwned')\n"
    )
    res = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "BASE_SHA": "a" * 40, "HEAD_SHA": "b" * 40, "PR_BODY": ""},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1
    assert not marker.exists()
