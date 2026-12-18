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
        "TAG": "v1.15.0-beta.24",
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


def test_release_yaml_tripwire_allows_official_immutable_refresh(tmp_path: Path) -> None:
    payload = json.dumps(
        {
            "author": {"login": "github-actions[bot]"},
            "draft": False,
            "immutable": True,
            "assets": [{"name": "nanit.zip", "uploader": {"login": "github-actions[bot]"}}],
        }
    )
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
            "immutable": False,
            "assets": [{"name": "nanit.zip", "uploader": {"login": "github-actions[bot]"}}],
        },
        {
            "author": {"login": "github-actions[bot]"},
            "draft": False,
            "immutable": True,
            "assets": [],
        },
    ],
)
def test_release_yaml_tripwire_rejects_rogue_or_mutable_release(
    tmp_path: Path, bad_release: dict[str, Any]
) -> None:
    code, out, calls = _run_github_release_step(
        tmp_path, tag_status=0, tag_http_code=200, tag_body=json.dumps(bad_release)
    )
    assert code == 1
    assert "refusing to edit" in out
    assert not any(c.startswith("release edit") for c in calls)


def test_auto_beta_checks_all_unshipped_prs_and_recovers_undispatched_beta(tmp_path: Path) -> None:
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "auto-beta.yaml").read_text())
    steps = workflow["jobs"]["beta-release"]["steps"]
    script = next(s["run"] for s in steps if s.get("id") == "pr")

    def git(cwd: Path, *args: str) -> str:
        res = subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        )
        return res.stdout.strip()

    # Case 1: superseded labelled merge followed by an unlabelled merge
    r1 = tmp_path / "case1"
    r1.mkdir()
    git(r1, "init", "-q", "-b", "main")
    for msg in ("feat: shipped (#10)", "fix: labelled (#11)", "docs: unlabelled (#12)"):
        git(
            r1,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            msg,
        )
        if "(#10)" in msg:
            git(r1, "tag", "v1.15.0-beta.23")
    head1 = git(r1, "rev-parse", "HEAD")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(
        "#!/bin/bash\n"
        'if [ "$1" = "pr" ] && [ "$3" = "11" ]; then echo \'["release:patch"]\'; exit 0; fi\n'
        'if [ "$1" = "pr" ]; then echo \'[]\'; exit 0; fi\n'
        'if [ "$1" = "api" ] && [ "$2" = "--include" ]; then printf "HTTP/2.0 404 Not Found\\r\\n\\r\\n{}"; exit 1; fi\n'
        'if [ "$1" = "api" ]; then echo \'{"workflow_runs":[]}\'; exit 0; fi\n'
        "exit 0\n"
    )
    (bin_dir / "gh").chmod(0o755)
    out1 = tmp_path / "gh_out1"
    out1.touch()
    res1 = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=r1,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "SHA": head1,
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_OUTPUT": str(out1),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res1.returncode == 0, res1.stdout + res1.stderr
    assert "release=true" in out1.read_text()

    # Case 2: unlabelled merge after a tagged-but-undispatched beta recovers dispatch for that tag
    r2 = tmp_path / "case2"
    r2.mkdir()
    git(r2, "init", "-q", "-b", "main")
    for msg in ("feat: tagged (#20)", "docs: later (#21)"):
        git(
            r2,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            msg,
        )
        if "(#20)" in msg:
            git(r2, "tag", "v1.15.0-beta.24")
    head2 = git(r2, "rev-parse", "HEAD")
    out2 = tmp_path / "gh_out2"
    out2.touch()
    res2 = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=r2,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "SHA": head2,
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_OUTPUT": str(out2),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res2.returncode == 0, res2.stdout + res2.stderr
    assert "release=false" in out2.read_text()
    assert "recover_tag=v1.15.0-beta.24" in out2.read_text()

    # Execute the actual recovery step and verify gh workflow run dispatch
    recover_script = next(
        s["run"] for s in steps if s.get("name") == "Recover undispatched beta release"
    )
    rec_calls = tmp_path / "rec_calls.txt"
    rec_calls.write_text("")
    rec_bin = tmp_path / "rec_bin"
    rec_bin.mkdir()
    (rec_bin / "gh").write_text(f'#!/bin/bash\necho "$*" >> "{rec_calls}"\nexit 0\n')
    (rec_bin / "gh").chmod(0o755)
    res_rec = subprocess.run(
        ["bash", "-e", "-c", recover_script],
        cwd=r2,
        env={
            "PATH": f"{rec_bin}:/usr/bin:/bin",
            "GITHUB_REPOSITORY": "o/r",
            "RECOVER_TAG": "v1.15.0-beta.24",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_rec.returncode == 0, res_rec.stdout + res_rec.stderr
    assert (
        "workflow run release.yaml --repo o/r --ref main -f tag_name=v1.15.0-beta.24"
        in rec_calls.read_text()
    )

    # Case 3: matching release.yaml run on page 2 of --paginate prevents duplicate dispatch
    bin_p2 = tmp_path / "bin_p2"
    bin_p2.mkdir()
    (bin_p2 / "gh").write_text(
        "#!/bin/bash\n"
        'if [ "$1" = "pr" ]; then echo \'[]\'; exit 0; fi\n'
        'if [ "$1" = "api" ] && [ "$2" = "--paginate" ]; then\n'
        '  echo \'{"workflow_runs":[{"display_title":"Release v1.15.0-beta.25"}]}\'\n'
        '  echo \'{"workflow_runs":[{"display_title":"Release v1.15.0-beta.24"}]}\'\n'
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "api" ] && [ "$2" = "--include" ]; then printf "HTTP/2.0 404 Not Found\\r\\n\\r\\n{}"; exit 1; fi\n'
        "exit 0\n"
    )
    (bin_p2 / "gh").chmod(0o755)
    out3 = tmp_path / "gh_out3"
    out3.touch()
    res3 = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=r2,
        env={
            "PATH": f"{bin_p2}:/usr/bin:/bin",
            "SHA": head2,
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_OUTPUT": str(out3),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res3.returncode == 0, res3.stdout + res3.stderr
    assert "recover_tag=\n" in out3.read_text()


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
