"""Tests for tools/verify.py and the Claude Code git guard."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


verify = _load("verify", ROOT / "tools" / "verify.py")
guard = _load("guard_git", ROOT / ".claude" / "hooks" / "guard-git.py")

HEAD = "a" * 40
OLDER = "b" * 40
RECEIPT = f"""```text
ha-nanit verify {HEAD[:12]} on fix/x (2 commits on origin/main 12345678)
  pass  tests     integration 960 passed
areas: entities
result: pass
```"""


def body(live: str = "Ran it in just dev on HA 2026.10.4; the sensor shows 22 °C.") -> str:
    return f"""## What does this do

Fixes the thing.

## Changelog

The temperature sensor no longer shows -1000.

## How I tested this

**Live test:** {live}

{RECEIPT}

## AI use

assisted (Claude Code)
"""


def problems(text: str, *, author: str = "someone", shas: list[str] | None = None):
    return verify.pr_body_problems(
        "fix: x", text, [], author, [OLDER, HEAD] if shas is None else shas
    )


# ─── Areas ────────────────────────────────────────────────────────────


def _names(files: list[str]) -> list[str]:
    areas, unmapped = verify.areas_for(files)
    return [a.name for a in areas] + [f"unmapped:{f}" for f in unmapped]


def test_areas_match_by_path() -> None:
    assert _names(["frontend/src/nanit-card.ts"]) == ["card"]
    assert _names(["custom_components/nanit/aionanit_sl/transport.py"]) == ["sound-light"]
    assert _names(["packages/aionanit/aionanit/camera.py"]) == ["streaming", "connection"]
    assert _names(["packages/aionanit/scripts/generate_proto.py"]) == ["protobuf"]


def test_fallback_areas_only_cover_what_nothing_else_does() -> None:
    assert _names(["packages/aionanit/aionanit/models.py"]) == ["library"]
    assert _names(["README.md"]) == ["docs"]
    assert _names(["tests/unit/test_hub.py"]) == ["tests"]
    assert _names(["AGENTS.md"]) == ["agent-rules"]
    assert _names(["custom_components/nanit/sensor.py", "README.md"]) == ["entities", "docs"]


def test_unmapped_files_are_reported() -> None:
    assert _names(["LICENSE"]) == ["unmapped:LICENSE"]
    assert "tools/verify-areas.toml" in verify.needs_text([], ["LICENSE"])


def test_every_tracked_file_has_an_area() -> None:
    files = verify.git("ls-files").splitlines()
    _, unmapped = verify.areas_for(files)
    assert set(unmapped) <= {"LICENSE"}


def test_docs_table_matches_the_areas_file() -> None:
    doc = (ROOT / "docs" / "VERIFYING.md").read_text()
    table = doc.split("<!-- areas:start", 1)[1].split("-->", 1)[1].split("<!-- areas:end -->")[0]
    assert table.strip() == verify.areas_markdown().strip(), (
        "Regenerate the table in docs/VERIFYING.md with `just verify areas --markdown`."
    )


# ─── Protobuf drift ───────────────────────────────────────────────────


def _fake_protoc(
    monkeypatch: pytest.MonkeyPatch, camera_module: bytes, env_protoc: str | None = None
) -> None:
    """Stand in for protoc 29.5 and generate_proto.py, writing the given nanit_pb2.py.

    protoc is on PATH, or at env_protoc when given (as $PROTOC).
    """
    sl = ROOT / "custom_components" / "nanit" / "aionanit_sl"
    protoc = env_protoc or "/usr/bin/protoc"
    if env_protoc:
        monkeypatch.setenv("PROTOC", env_protoc)
    else:
        monkeypatch.delenv("PROTOC", raising=False)

    def fake_run(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        if args == (protoc, "--version"):
            return subprocess.CompletedProcess(args, 0, "libprotoc 29.5\n", "")
        if args[0] == protoc:
            out = Path(args[1].removeprefix("--python_out="))
            for name in ("sound_light_pb2.py", "sound_light_pb2.pyi"):
                (out / name).write_bytes((sl / name).read_bytes())
        else:
            assert "packages/aionanit/scripts/generate_proto.py" in args
            (Path(args[-1]) / "nanit_pb2.py").write_bytes(camera_module)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(verify, "run", fake_run)
    monkeypatch.setattr(
        verify.shutil, "which", lambda name: name if "/" in name else f"/usr/bin/{name}"
    )


def test_protobuf_check_compares_the_camera_module(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_protoc(monkeypatch, b"stale\n")
    check = verify.protobuf_check(True)
    assert check.status == "fail"
    assert check.detail == "nanit_pb2.py doesn't match the .proto"


def test_protobuf_check_passes_when_both_modules_match(monkeypatch: pytest.MonkeyPatch) -> None:
    camera = ROOT / "packages" / "aionanit" / "aionanit" / "proto" / "nanit_pb2.py"
    _fake_protoc(monkeypatch, camera.read_bytes())
    assert verify.protobuf_check(True).status == "pass"


def test_protobuf_check_uses_protoc_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    camera = ROOT / "packages" / "aionanit" / "aionanit" / "proto" / "nanit_pb2.py"
    _fake_protoc(monkeypatch, camera.read_bytes(), env_protoc="/opt/protoc-29.5/bin/protoc")
    assert verify.protobuf_check(True).status == "pass"


# ─── PR description ───────────────────────────────────────────────────


def test_complete_description_passes() -> None:
    assert problems(body()) == ([], [])


def test_template_fails_with_every_missing_part() -> None:
    template = (ROOT / ".github" / "pull_request_template.md").read_text()
    errors, warnings = verify.pr_body_problems("chore: x", template, [], "someone", [HEAD])
    text = " ".join(errors)
    assert "'## AI use' is missing or empty" in text
    assert "'### Live test'" in text
    assert any("no `just verify` receipt" in w for w in warnings)


def test_live_test_must_say_something() -> None:
    errors, _ = problems(body(live=""))
    assert any("'### Live test'" in e for e in errors)
    assert problems(body(live="not tested live: no camera here"))[0] == []


@pytest.mark.parametrize(
    "label",
    [
        "- Live test: ran it",
        "> Live test: ran it",
        "- **Live test:** ran it",
        "### Live test\n\nran it",
    ],
)
def test_live_test_label_forms(label: str) -> None:
    assert problems(body().replace("**Live test:** ", label + "\n\n", 1))[0] == []


def test_filled_in_template_passes() -> None:
    template = (ROOT / ".github" / "pull_request_template.md").read_text()
    filled = (
        template.replace("## Changelog\n", "## Changelog\n\nThe sensor shows the right value.\n")
        .replace("## AI use\n", "## AI use\n\nnone\n")
        .replace("unchanged. -->\n", "unchanged. -->\n\n" + RECEIPT + "\n")
    )
    assert any("'### Live test'" in e for e in problems(filled)[0])
    # Written under the template's comment, as prose or as a list.
    for live in ("Ran it in just dev; the sensor shows 22 °C.", "- just dev\n- sensor shows 22 °C"):
        text = filled.replace("\n-->\n\n<!-- Run", f"\n-->\n\n{live}\n\n<!-- Run", 1)
        assert text != filled
        assert problems(text)[0] == [], live


@pytest.mark.parametrize(
    "live",
    [
        "#212 no longer reproduces on my Cam v2 in just dev.",
        "#### Setup\n\nHA 2026.10.4 in just dev, the sensor shows 22 °C.",
    ],
)
def test_live_test_heading_keeps_lines_that_start_with_hash(live: str) -> None:
    text = body(live="").replace("**Live test:** ", "### Live test\n\n" + live + "\n", 1)
    assert problems(text)[0] == [], live


def test_empty_live_test_is_not_filled_by_a_later_line() -> None:
    errors, _ = problems(body(live="\n\nScreenshots below."))
    assert any("'### Live test'" in e for e in errors)
    errors, _ = problems(body().replace("**Live test:** ", "### Live test\n\n### Notes\n"))
    assert any("'### Live test'" in e for e in errors)


def test_receipt_from_another_commit_only_warns() -> None:
    errors, warnings = problems(body(), shas=["c" * 40])
    assert errors == []
    assert any("not in this PR" in w for w in warnings)


def test_missing_receipt_only_warns() -> None:
    errors, warnings = problems(body().replace(RECEIPT, ""))
    assert errors == []
    assert any("no `just verify` receipt" in w for w in warnings)


def test_receipt_for_an_older_commit_warns() -> None:
    errors, warnings = problems(body(), shas=[HEAD, OLDER])
    assert errors == []
    assert any("older commit" in w for w in warnings)


@pytest.mark.parametrize("result", ["result: fail", "result: pass-with-errors", ""])
def test_receipt_must_say_pass_exactly(result: str) -> None:
    errors, _ = problems(body().replace("result: pass", result))
    assert any("result: pass" in e for e in errors)


def test_result_outside_the_receipt_block_does_not_count() -> None:
    text = body().replace("result: pass\n```", "```\n\nresult: pass")
    errors, _ = problems(text)
    assert any("result: pass" in e for e in errors)


def test_live_label_inside_a_code_block_does_not_count() -> None:
    text = body(live="").replace(RECEIPT, "```\nLive test: fake\n```\n" + RECEIPT)
    errors, _ = problems(text)
    assert any("'### Live test'" in e for e in errors)


def test_receipt_must_be_in_a_closed_code_block() -> None:
    unfenced = body().replace("```text\n", "").replace("result: pass\n```", "result: pass")
    assert any("no `just verify` receipt" in w for w in problems(unfenced)[1])
    unclosed = body().replace("result: pass\n```", "result: pass")
    assert any("no `just verify` receipt" in w for w in problems(unclosed)[1])


def test_longer_fences_work() -> None:
    text = body().replace("```text", "````text").replace("result: pass\n```", "result: pass\n````")
    assert problems(text) == ([], [])
    hidden = body(live="").replace(RECEIPT, "````\nLive test: fake\n```\n````\n" + RECEIPT)
    assert any("'### Live test'" in e for e in problems(hidden)[0])


def test_local_run_only_warns_about_a_failed_receipt() -> None:
    failed = body().replace("result: pass", "result: fail")
    errors, warnings = verify.pr_body_problems(
        "fix: x", failed, [], "someone", ["c" * 40], new_receipt=True
    )
    assert errors == []
    assert any("not in this PR" in w and "replace it" in w for w in warnings)
    assert any("result: pass" in w for w in warnings)


def test_bots_skip_the_written_sections() -> None:
    assert verify.pr_body_problems("chore(deps): bump x", "", [], "dependabot[bot]", []) == (
        [],
        [],
    )


def test_older_prs_skip_the_written_sections() -> None:
    old_body = "## Changelog\n\nThe sensor works.\n"
    legacy = verify.LEGACY_LAST_PR
    assert verify.pr_body_problems("fix: x", old_body, [], "someone", [], number=legacy) == ([], [])
    assert verify.pr_body_problems("fix: x", old_body, [], "someone", [], number=legacy + 1)[0]


def test_title_and_changelog_rules_still_apply() -> None:
    errors, _ = verify.pr_body_problems("Fix stuff", body(), [], "someone", [HEAD])
    assert any("conventional commit" in e for e in errors)


# ─── Commits ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "line",
    [
        "Co-Authored-By: Claude <noreply@anthropic.com>",
        "Co-authored-by: Claude Opus 5 <claude@example.com>",
        "Co-authored-by: Claude Sonnet 4.5 <noreply@example.com>",
        "Co-authored-by: Sisyphus <clio-agent@sisyphuslabs.ai>",
        "Ultraworked with [Sisyphus](https://github.com/code-yeongyu/oh-my-opencode)",
        "Co-authored-by: Copilot <175728472+Copilot@users.noreply.github.com>",
        "co-authored-by: codex <codex@openai.com>",
        "Co-authored-by: Cursor Agent <cursoragent@cursor.com>",
        "Co-authored-by: chatgpt-codex-connector[bot] <199175422+chatgpt-codex-connector[bot]@users.noreply.github.com>",
        "Co-authored-by: devin-ai-integration[bot] <158243242+devin-ai-integration[bot]@users.noreply.github.com>",
        "🤖 Generated with [Claude Code](https://claude.com/claude-code)",
    ],
)
def test_ai_attribution_is_found(line: str) -> None:
    assert verify.ai_attribution(f"fix: x\n\nBody.\n\n{line}\n") == line


@pytest.mark.parametrize(
    "message",
    [
        "fix: x\n\nCo-authored-by: Jordan <com6056@gmail.com>",
        "fix: x\n\nCo-authored-by: Claudette Smith <claudette@example.com>",
        "fix: x\n\nCo-authored-by: Claude Monet <claude@example.com>",
        "fix: x\n\nCo-authored-by: Devin Smith <devin@example.com>",
        "fix: x\n\nCo-authored-by: Jules Martin <jules@example.org>",
        "fix: x\n\nCo-authored-by: Sam Altwork <sam@openai.com>",
        "fix: x\n\nCo-authored-by: Dario <dario@anthropic.com>",
        "docs: explain diagnostics generated with Cursor",
        "fix: x\n\nThe old card was generated with a script, not by Claude.",
    ],
)
def test_no_false_ai_attribution(message: str) -> None:
    assert verify.ai_attribution(message) is None


@pytest.mark.parametrize(
    ("subject", "ok"),
    [
        ("fix: handle token refresh", True),
        ("feat(aionanit)!: drop python 3.12", True),
        ("fixup! fix: handle token refresh", True),
        ("Merge branch 'main' into fix/x", True),
        ("Fixed the thing", False),
        ("wip", False),
    ],
)
def test_subjects(subject: str, ok: bool) -> None:
    assert (verify.subject_error(subject) is None) is ok


def test_commit_msg_hook(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text("fix: handle token refresh\n\n# Please enter the commit message\n")
    assert verify.cmd_commit_msg(str(msg)) == 0
    msg.write_text("fix: x\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n")
    assert verify.cmd_commit_msg(str(msg)) == 1
    assert "credits an AI tool" in capsys.readouterr().err
    msg.write_text("updated stuff\n")
    assert verify.cmd_commit_msg(str(msg)) == 1


def test_is_signed_reads_the_signature_header(monkeypatch: pytest.MonkeyPatch) -> None:
    header = "tree 1\nauthor a <a@b> 1 +0000\ncommitter a <a@b> 1 +0000\n"
    signed = header + "gpgsig -----BEGIN SSH SIGNATURE-----\n x\n -----END SSH SIGNATURE-----\n"
    commits = {"s": signed + "\nfix: x", "u": header + "\nfix: x\n\ngpgsig in the body"}
    monkeypatch.setattr(verify, "git", lambda *args: commits[args[-1]])
    assert verify.is_signed("s")
    assert not verify.is_signed("u")


def test_dirty_tree_lists_the_files_and_warns_about_local_data(
    capsys: pytest.CaptureFixture[str],
) -> None:
    dirty = "?? dev/ha-config/\n M tools/verify.py"
    tree = verify.branch_checks("origin/main", [], dirty)[0]
    assert (tree.status, tree.name) == ("fail", "tree")
    verify.print_checks([tree])
    verify.print_fixes([tree])
    out = capsys.readouterr().out
    assert "  fail  tree      2 uncommitted or untracked files\n" in out
    assert "?? dev/ha-config/" in out
    assert "   M tools/verify.py" in out  # the status column stays aligned
    assert "never commit local data such as dev/ha-config/" in out


def test_git_status_keeps_the_first_status_column(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess

    for role in ("AUTHOR", "COMMITTER"):  # CI runners have no git identity
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.com")
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    (tmp_path / "a").write_text("1")
    verify.git("add", "a")
    verify.git("commit", "-q", "--no-gpg-sign", "-m", "chore: a")
    (tmp_path / "a").write_text("2")
    (tmp_path / "b").write_text("1")
    assert verify.git_status() == " M a\n?? b"


def test_dirty_tree_list_is_capped() -> None:
    dirty = "\n".join(f"?? f{i}" for i in range(25))
    detail = verify.branch_checks("origin/main", [], dirty)[0].detail
    assert "?? f19" in detail
    assert "?? f20" not in detail
    assert detail.endswith("and 5 more")


# ─── Code checks ──────────────────────────────────────────────────────


def _code_checks(monkeypatch: pytest.MonkeyPatch, e2e_code: int, e2e_out: str) -> dict:
    def fake_run(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        if "tests/e2e/" in args:
            return subprocess.CompletedProcess(args, e2e_code, e2e_out, "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(verify, "run", fake_run)
    return {check.name: check for check in verify.code_checks([], clean=True)}


def test_e2e_line_counts_the_passed_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    check = _code_checks(monkeypatch, 0, "........\n8 passed, 12 warnings in 1.1s\n")["e2e"]
    assert (check.status, check.detail) == ("pass", "simulated Nanit 8 passed")


def test_e2e_line_without_a_count_still_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    check = _code_checks(monkeypatch, 0, "")["e2e"]
    assert (check.status, check.detail) == ("pass", "simulated Nanit ? passed")


def test_e2e_failure_shows_the_output(monkeypatch: pytest.MonkeyPatch) -> None:
    out = "FAILED tests/e2e/test_simulated_nanit.py::test_x\n1 failed, 7 passed in 1.2s\n"
    check = _code_checks(monkeypatch, 1, out)["e2e"]
    assert check.status == "fail"
    assert "1 failed, 7 passed" in check.detail
    assert check.fix == "Fix the failing end-to-end tests."


# ─── CI (PR Metadata) ─────────────────────────────────────────────────


def _commit(sha: str, verified: bool, reason: str = "valid", message: str = "fix: x") -> dict:
    return {
        "sha": sha,
        "commit": {"message": message, "verification": {"verified": verified, "reason": reason}},
    }


def _run_pr(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    commits: list[dict],
    text: str,
    number: str = "300",
) -> int:
    def fake_api(url: str, token: str) -> list:
        return commits if "/commits" in url else [{"filename": "custom_components/nanit/sensor.py"}]

    monkeypatch.setattr(verify, "_api", fake_api)
    for key, value in {
        "GITHUB_REPOSITORY": "wealthystudent/ha-nanit",
        "PR_NUMBER": number,
        "GH_TOKEN": "t",
        "PR_TITLE": "fix: x",
        "PR_BODY": text,
        "PR_LABELS": json.dumps([]),
        "PR_AUTHOR": "someone",
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
    }.items():
        monkeypatch.setenv(key, value)
    return int(verify.cmd_pr())


def test_ci_passes_a_signed_complete_pr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run_pr(monkeypatch, tmp_path, [_commit(OLDER, True), _commit(HEAD, True)], body()) == 0
    assert "Entities and their states" in (tmp_path / "summary.md").read_text()


def test_ci_names_unverified_commits_and_why(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commits = [_commit(OLDER, False, "unsigned"), _commit(HEAD, False, "unknown_key")]
    assert _run_pr(monkeypatch, tmp_path, commits, body()) == 1
    out = capsys.readouterr().out
    assert "2 of 2" in out
    assert "it isn't signed" in out
    assert "isn't on the author's GitHub account as a signing key" in out


def test_ci_fails_when_github_lists_fewer_commits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PR_COMMITS", "300")
    assert _run_pr(monkeypatch, tmp_path, [_commit(OLDER, True), _commit(HEAD, True)], body()) == 1
    assert "only 2 of this PR's 300 commits" in capsys.readouterr().out


def test_ci_fails_when_the_head_moved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PR_HEAD_SHA", "d" * 40)
    assert _run_pr(monkeypatch, tmp_path, [_commit(OLDER, True), _commit(HEAD, True)], body()) == 1
    assert "moved to a new head" in capsys.readouterr().out


def test_ci_holds_older_prs_to_the_old_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old_body = "## Changelog\n\nThe sensor works.\n"
    commits = [_commit(HEAD, True)]
    assert _run_pr(monkeypatch, tmp_path, commits, old_body, str(verify.LEGACY_LAST_PR)) == 0
    assert _run_pr(monkeypatch, tmp_path, commits, old_body) == 1
    unsigned = [_commit(HEAD, False, "unsigned")]
    assert _run_pr(monkeypatch, tmp_path, unsigned, old_body, "1") == 1
    assert "it isn't signed" in capsys.readouterr().out


def test_ci_rejects_ai_trailers_in_commits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trailer = "fix: x\n\nCo-Authored-By: Claude <noreply@anthropic.com>"
    assert _run_pr(monkeypatch, tmp_path, [_commit(HEAD, True, message=trailer)], body()) == 1
    assert "credits an AI tool" in capsys.readouterr().out


# ─── Claude Code git guard ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("command", "blocked"),
    [
        ("git push --force-with-lease", False),
        ("git push origin fix/x --force-with-lease=fix/x:abc123", False),
        ('git rebase --force-rebase --gpg-sign "$(git merge-base HEAD origin/main)"', False),
        ("git config --get commit.gpgsign", False),
        ("git config get commit.gpgsign", False),
        ("git push -u origin HEAD", False),
        ("git push origin fix/x > push.log 2>&1 | tail -3", False),
        ("git config --unset commit.gpgsign", True),
        ("git config set commit.gpgsign false", True),
        ("git config unset user.signingkey", True),
        ("git config --file .git/config commit.gpgsign false", True),
        ("git config -f x.cfg --get commit.gpgsign", False),
        ("git config --file x.cfg --get commit.gpgsign true", False),
        ("git push --force", True),
        ("git push -uf origin fix/x", True),
        ("git push origin +fix/x", True),
        ("git push --all origin", True),
        ("git push origin HEAD \\\n  --force", True),
        ("git push origin fix/x # publish it\ngit status", False),
        ("git push origin HEAD >$(git rev-parse --show-toplevel)/push.log --force", True),
        ("git commit -m 'docs: describe `git push --force` in the guard'", False),
        ("git commit -m 'docs: $(git push --force) is blocked'", False),
        ('git commit -m "fix: x" -m "from `git rev-parse HEAD`"', False),
        ("git commit -m \"$(cat <<'EOF'\ndocs: describe `git push --force`\nEOF\n)\"", False),
        ("git commit -m \"$(cat <<'EOF'\nfix: keep the user's session\nEOF\n)\" --no-verify", True),
        (
            "git commit -F - <<'EOF'\ndocs: `git push --force` isn't run\nEOF\ngit push --force",
            True,
        ),
        ("git push origin fix/x # don't push main", False),
        ("git commit -F - <<EOF\ndocs: don't run `git push --force`\nEOF", True),
        ('git commit -F - <<EOF\nfix: keep the user\'s "session" # 12\nEOF', False),
        ("git push origin $(git rev-parse HEAD):fix/x", False),
        ("if git diff --quiet; then git push --force origin fix/x; fi", True),
        ("while true; do git commit --no-verify -m x; done", True),
        ("git grep -n -- '--no-verify'", False),
        ("git config --global --remove-section gpg", True),
        ("git config --rename-section commit old", True),
        ("git config --remove-section alias", False),
        ("git config remove-section --global gpg", True),
        ("git config rename-section commit old", True),
        ("git config edit --local", True),
        ("git config -e --global", True),
        ("git config --global -t bool commit.gpgsign false", True),
        ("git config -t bool --get commit.gpgsign", False),
        ("git config remove-section alias", False),
        ("git log --oneline --grep '--no-gpg-sign'", False),
        ("git -c commit.gpgsign=false commit -m 'fix: x'", True),
        ("git config commit.gpgsign false", True),
        ("cd x && git commit -n -m 'fix: x'", True),
        ("git commit --no-gpg-sign -m 'fix: x'", True),
        # Syncing a fork's own main is the pre-push hook's call, which knows the remote.
        ("git fetch upstream && git merge upstream/main && git push origin main", False),
        ("git checkout -b feat/x && git push -u origin HEAD", False),
        # A shell reading a heredoc runs its body.
        ("bash <<'EOF'\ngit push --force origin feat\nEOF", True),
        ("env FOO=1 bash -s <<EOF\ngit commit --no-verify -m x\nEOF", True),
        ("cat <<'EOF'\ngit push --force origin feat\nEOF", False),
        ("cat <(git push --force origin feat)", True),
        ("diff <(git log) >(git push -f origin feat)", True),
        ("echo $((1<<b))\ngit push --force", True),
        ('echo "$((1<<2))" && git push origin fix/x', False),
        ("echo $(( $(git push --force) + 1 ))", True),
        # git takes unique prefixes of long options, and clusters of short ones.
        ("git commit --no-veri -m 'fix: x'", True),
        ("git push --no-verif origin fix/x", True),
        ("git commit --no-gpg -m 'fix: x'", True),
        ("git commit -nm 'fix: x'", True),
        ("git commit -anm 'fix: x'", True),
        ("git commit -mn", False),  # the message is "n"
        ("git push -n origin fix/x", False),  # --dry-run for push
        ("git commit --no-verbose -m 'fix: x'", False),
        # Hooks off through config or the environment.
        ("git -c core.hooksPath=/dev/null push origin fix/x", True),
        ("git config core.hooksPath /dev/null", True),
        ("git config --get core.hooksPath", False),
        (
            "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=commit.gpgsign GIT_CONFIG_VALUE_0=false git commit",
            True,
        ),
        ("SKIP=commit-message git commit -m 'fix: x'", True),
        ("env SKIP=ruff git commit -m 'fix: x'", True),
        ("export GIT_CONFIG_PARAMETERS=\"'commit.gpgsign=false'\"", True),
        ("SKIP=1 make test", False),
        ("FOO=1 git push origin fix/x", False),
        ("git branch | xargs git push --force", True),
        ("git branch | xargs -I {} git push origin {} --force", True),
        ("git commit --no-g -m 'fix: x'", True),
        ("git commit -m 'fix: x' -m '-nm and --no-verify are caught now'", False),
        ("git commit -am '--no-gpg-sign'", False),
        ("GIT_CONFIG_NOSYSTEM=1 git log -1", False),
        ("git config --unset core.hooksPath", False),
        ("SKIP=x; export SKIP; git commit -m 'fix: x'", True),
        ("git --config-env=core.hooksPath=HOOKS commit -m 'fix: x'", True),
        ("cat <<'EOF' | bash\ngit push --force origin feat\nEOF", True),
        ("echo 'git push --force origin feat' | bash", True),
        ("bash <<< 'git push --force origin feat'", True),
        ("eval git push --force", True),
        ("watch -n 5 git push --force", True),
        ("xargs -J % git push --force origin %", True),
        ("xargs --max-procs 2 git push --force", True),
        ("python3 <<'EOF'\nprint('git push --force')\nEOF", False),
        ("bash <<'EOF'\ngit status\nEOF", False),
        ("git ls-files | xargs grep -n foo", False),
        ("echo 'git push --force' | grep push", False),
    ],
)
def test_guard(command: str, blocked: bool, checkout: Path) -> None:
    reasons = [guard.problem(words, str(checkout)) for words in guard.segments(command)]
    assert any(reasons) is blocked


@pytest.fixture(scope="module")
def checkout(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _setup_checkout(tmp_path_factory.mktemp("checkout"))


def _setup_checkout(path: Path, *, hook: bool = True) -> Path:
    """An ha-nanit-like repo, with the pre-push hook `just setup` installs."""
    import subprocess

    subprocess.run(["git", "init", "-q", "-b", "fix/x", str(path)], check=True)
    (path / "tools").mkdir()
    (path / "tools" / "verify.py").write_text("")
    if hook:
        (path / ".git" / "hooks" / "pre-push").write_text(verify.PRE_PUSH_HOOK)
    return path


def test_guard_waits_for_the_pre_push_hook(tmp_path: Path) -> None:
    push = guard.segments("git push -u origin HEAD")[0]
    bare = _setup_checkout(tmp_path / "bare", hook=False)
    assert "just setup" in (guard.problem(push, str(bare)) or "")
    ready = _setup_checkout(tmp_path / "ready")
    assert guard.problem(push, str(ready)) is None
    # A core.hooksPath elsewhere means git never runs the repo's hook.
    import subprocess

    subprocess.run(
        ["git", "-C", str(ready), "config", "core.hooksPath", str(tmp_path / "elsewhere")],
        check=True,
    )
    assert "just setup" in (guard.problem(push, str(ready)) or "")
    # Another repo, or no repo, is not ours to judge.
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path / "other")], check=True)
    assert guard.problem(push, str(tmp_path / "other")) is None
    assert guard.problem(guard.segments(f"git -C {bare} push")[0], str(tmp_path)) is not None


@pytest.mark.parametrize(
    "command",
    [
        "timeout 120 git push --force",
        "timeout -k 5 60 git push --force",
        "env git push --force",
        "env -u X FOO=1 git push --force",
        "nice -n 5 git push --force",
        "/usr/bin/git push --force",
        "sh -c 'git push --force'",
        "sh -c 'git push --force && echo done'",
        "bash -lc 'git push --force origin feat'",
        "sh -xc 'git commit --no-verify -m x'",
        'git status >"$(git push --force origin feat)"',
        "git status >`git push --force origin feat`",
        "echo `git push --force`",
        "git status; timeout 60 git push --force",
        "git status # check the branch\ngit push --force",
        'bash -c "cd x && git push origin +fix/x"',
        "(git push --force)",
        'echo "$(git push --force)"',
    ],
)
def test_guard_sees_through_wrappers(command: str) -> None:
    assert any(guard.problem(words, "/") for words in guard.segments(command)), command


def test_guard_blocks_when_it_cannot_check(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io

    event = {"tool_input": {"command": "git -C missing push"}, "cwd": "/nonexistent-dir"}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    assert guard.main() == 2
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert guard.main() == 2
    assert "check itself failed" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_input": {"command": "ls"}})))
    assert guard.main() == 0


def _temp_repo(monkeypatch: pytest.MonkeyPatch, path: Path):
    """A repo with one commit on main, tracked as origin/main, and verify pointed at it."""
    import subprocess

    for role in ("AUTHOR", "COMMITTER"):  # CI runners have no git identity
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.com")

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", "chore: base")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    monkeypatch.setattr(verify, "ROOT", path)
    return git


def test_pre_push_checks_every_pushed_ref(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git = _temp_repo(monkeypatch, tmp_path)
    head = git("rev-parse", "HEAD")
    unsigned = git("commit-tree", "HEAD^{tree}", "-p", head, "-m", "fix: unsigned")
    zero = "0" * 40
    good = f"refs/heads/a {head} refs/heads/a {head}"
    bad = f"refs/heads/b {unsigned} refs/heads/b {head}"
    deletion = f"(delete) {zero} refs/heads/c {head}"
    new_branch = f"refs/heads/d {unsigned} refs/heads/d {zero}"
    assert verify.cmd_pre_push("origin", [good, deletion]) == 0
    assert verify.cmd_pre_push("origin", [good, bad]) == 1
    assert verify.cmd_pre_push("origin", [new_branch]) == 1
    assert "fix: unsigned is not signed" in capsys.readouterr().err


def test_pre_push_checks_a_recreated_branch_with_a_stale_tracking_ref(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git = _temp_repo(monkeypatch, tmp_path)
    unsigned = git("commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "fix: unsigned")
    # The branch was deleted on GitHub but this clone still tracks its old tip.
    git("update-ref", "refs/remotes/origin/fix-x", unsigned)
    push = f"refs/heads/fix-x {unsigned} refs/heads/fix-x {'0' * 40}"
    assert verify.cmd_pre_push("origin", [push]) == 1
    assert "fix: unsigned is not signed" in capsys.readouterr().err


def test_pre_push_stops_a_push_to_main_upstream_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git = _temp_repo(monkeypatch, tmp_path)
    head = git("rev-parse", "HEAD")
    upstream = "git@github.com:wealthystudent/ha-nanit.git"
    to_main = f"refs/heads/fix-x {head} refs/heads/main {head}"
    deletion = f"(delete) {'0' * 40} refs/heads/main {head}"
    branch = f"refs/heads/fix-x {head} refs/heads/fix-x {'0' * 40}"
    assert verify.cmd_pre_push("origin", [to_main], upstream) == 1
    assert verify.cmd_pre_push("origin", [deletion], upstream) == 1
    assert (
        verify.cmd_pre_push(
            "upstream", [branch, to_main], "https://github.com/wealthystudent/ha-nanit"
        )
        == 1
    )
    assert "never push to main on upstream" in capsys.readouterr().err
    # A fork's own main, and a branch upstream, are fine.
    assert verify.cmd_pre_push("origin", [to_main], "git@github.com:someone/ha-nanit.git") == 0
    assert verify.cmd_pre_push("origin", [branch], upstream) == 0
    assert verify.cmd_pre_push("origin", [to_main], upstream.replace("wealthy", "Wealthy")) == 1
    # A push straight to a url, from a hook of your own that passes only $1.
    assert verify.cmd_pre_push(upstream, [to_main]) == 1
    # Without the url (an older hook), the remote's name decides.
    git("remote", "add", "origin", upstream)
    assert verify.cmd_pre_push("origin", [to_main]) == 1
    assert verify.cmd_pre_push("fork", [to_main]) == 0


def test_pre_push_hook_hands_over_the_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import io

    assert '"$@"' in verify.PRE_PUSH_HOOK
    _temp_repo(monkeypatch, tmp_path)
    head = verify.git("rev-parse", "HEAD")
    monkeypatch.setattr("sys.stdin", io.StringIO(f"refs/heads/x {head} refs/heads/main {head}\n"))
    assert verify.main(["pre-push", "fork", "git@github.com:wealthystudent/ha-nanit.git"]) == 1


def test_pre_push_needs_upstream_main(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import subprocess

    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    assert verify.cmd_pre_push("origin", [f"refs/heads/x {'a' * 40} refs/heads/x {'0' * 40}"]) == 1
    assert "git fetch origin main" in capsys.readouterr().err
    # Deleting a branch, or a push with nothing to send, needs no main.
    assert verify.cmd_pre_push("origin", [f"(delete) {'0' * 40} refs/heads/x {'a' * 40}"]) == 0
    assert verify.cmd_pre_push("origin", []) == 0


def test_install_hooks_stays_out_of_a_shared_hooks_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import subprocess

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    repo, shared = tmp_path / "repo", tmp_path / "shared-hooks"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    monkeypatch.setattr(verify, "ROOT", repo)
    subprocess.run(["git", "config", "--global", "core.hooksPath", str(shared)], check=True)
    assert verify.cmd_install_hooks() == 1
    assert "core.hooksPath is set" in capsys.readouterr().out
    assert not (shared / "pre-push").exists()
    subprocess.run(["git", "config", "--global", "--unset", "core.hooksPath"], check=True)
    assert verify.cmd_install_hooks() == 0
    assert (repo / ".git" / "hooks" / "pre-push").exists()
