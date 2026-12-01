"""Tests for tools/release_notes.py (release notes from PR Changelog sections)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


def _load() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "tools" / "release_notes.py"
    spec = importlib.util.spec_from_file_location("release_notes", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["release_notes"] = module
    spec.loader.exec_module(module)
    return module


rn = _load()

TEMPLATE_BODY = """## What does this do

Fixes the thing.

## Changelog

<!-- One or more user-facing sentences, or "none". -->
Live video now starts on installs without `default_config:`.

## How I tested this

Dev instance.
"""


def test_changelog_section_extracts_text_between_headings() -> None:
    assert (
        rn.changelog_section(TEMPLATE_BODY)
        == "Live video now starts on installs without `default_config:`."
    )


@pytest.mark.parametrize("value", ["none", "None", "None.", "n/a", "-", "no"])
def test_changelog_opt_out(value: str) -> None:
    body = f"## Changelog\n\n{value}\n"
    assert rn.changelog_section(body) is None
    assert rn.changelog_state(body) == "none"


@pytest.mark.parametrize("value", ["", "<!-- only a comment -->"])
def test_changelog_empty(value: str) -> None:
    body = f"## Changelog\n\n{value}\n\n## How I tested this\n\nDev instance."
    assert rn.changelog_section(body) is None
    assert rn.changelog_state(body) == "empty"


def test_changelog_section_missing() -> None:
    assert rn.changelog_section("Just a description.") is None
    assert rn.changelog_section(None) is None
    assert rn.changelog_state("Just a description.") == "missing"


def test_changelog_heading_in_code_block_is_ignored() -> None:
    body = (
        "Template example:\n\n```md\n## Changelog\n\nnot this\n```\n\n## Changelog\n\nReal entry.\n"
    )
    assert rn.changelog_section(body) == "Real entry."


def test_changelog_keeps_code_block_inside_entry() -> None:
    body = "## Changelog\n\nSet this:\n```yaml\n## not a heading\n```\n## Next\nignored"
    assert rn.changelog_section(body) == "Set this:\n```yaml\n## not a heading\n```"


def test_changelog_section_keeps_subheadings() -> None:
    body = "## Changelog\n\n### Detail\nText\n## Next\nignored"
    assert rn.changelog_section(body) == "### Detail\nText"


@pytest.mark.parametrize(
    ("title", "section"),
    [
        ("feat: add night vision toggle", "feat"),
        ("fix(sl): keep light color", "fix"),
        ("feat!: drop legacy entities", "breaking"),
        ("chore: bump deps", "other"),
        ("not conventional", "other"),
    ],
)
def test_section_for(title: str, section: str) -> None:
    assert rn.section_for(title) == section


def test_format_entry_paragraph_becomes_one_bullet() -> None:
    entry = rn.Entry(12, "fix", "First line\ncontinues here.", "someone")
    assert rn.format_entry(entry) == ["- First line continues here. (#12)"]


def test_format_entry_bullets_each_get_ref() -> None:
    entry = rn.Entry(7, "feat", "- One\n  wrapped\n* Two", "someone")
    assert rn.format_entry(entry) == ["- One", "  wrapped (#7)", "- Two (#7)"]


def test_render_groups_sections_and_credits_humans() -> None:
    entries = [
        rn.Entry(3, "fix", "Fixed B.", "alice"),
        rn.Entry(1, "feat", "Added A.", "bob"),
        rn.Entry(2, "breaking", "Removed C.", "alice"),
        rn.Entry(4, "other", "Changed D.", "app/github-actions"),
    ]
    notes = rn.render(entries, "o/r", "v1.0.0", "v1.1.0")
    assert notes.index("## Breaking changes") < notes.index("## Added") < notes.index("## Fixed")
    assert "- Added A. (#1)" in notes
    assert "Thanks to @alice, @bob." in notes
    assert notes.rstrip().endswith("https://github.com/o/r/compare/v1.0.0...v1.1.0")


def test_render_empty() -> None:
    assert rn.render([], "o/r", None, "v0.1.0") == "No user-facing changes.\n"


def _check(
    monkeypatch: pytest.MonkeyPatch, title: str, body: str, labels: list[str] | None = None
) -> int:
    monkeypatch.setenv("PR_TITLE", title)
    monkeypatch.setenv("PR_BODY", body)
    monkeypatch.setenv("PR_LABELS", json.dumps(labels or []))
    return int(rn.check_pr())


def test_check_rejects_non_conventional_title(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _check(monkeypatch, "Update stuff", TEMPLATE_BODY) == 1


def test_check_fix_needs_text_or_explicit_none(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _check(monkeypatch, "fix: x", "no section") == 1
    assert _check(monkeypatch, "fix: x", "## Changelog\n\nnone") == 0
    assert _check(monkeypatch, "fix: x", "## Changelog\n\nNone.") == 0
    assert _check(monkeypatch, "fix: x", TEMPLATE_BODY) == 0


def test_check_untouched_template_fails_for_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    template = Path(__file__).resolve().parents[2] / ".github" / "pull_request_template.md"
    assert _check(monkeypatch, "fix: x", template.read_text()) == 1
    assert _check(monkeypatch, "chore: x", template.read_text()) == 0


def test_check_release_label_needs_real_entry(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = "## Changelog\n\nnone"
    assert _check(monkeypatch, "chore: x", body, ["release:patch"]) == 1
    assert "needs a user-facing entry" in capsys.readouterr().out
    assert _check(monkeypatch, "chore: x", TEMPLATE_BODY, ["release:patch"]) == 0


def test_check_chore_without_section_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _check(monkeypatch, "chore(deps): bump ruff", "") == 0


def test_entries_come_from_the_squash_commit_not_the_live_pr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for role in ("AUTHOR", "COMMITTER"):  # CI runners have no git identity
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.com")
    monkeypatch.chdir(tmp_path)
    rn.git("init", "-q", "-b", "main")
    newer = rn.LIVE_CHANGELOG_LAST_PR + 1
    for message in (
        "chore: base",
        "feat: add night vision (#1)\n\n## Changelog\n\nAdds a night vision toggle.",
        "fix: old style (#2)\n\nNo template back then.",
        "chore: tidy (#3)\n\n## Changelog\n\nnone",
        "fix: wrapped (#4)\n\n## Changelog\n\nGitHub wraps the squash\nbody at 72 columns.",
        "docs: direct commit\n\n## Changelog\n\nNot a PR.",
        f"refactor: section deleted before merge (#{newer})\n\nNo Changelog here.",
    ):
        rn.git("commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", message)

    # Each PR's description as it reads now, after merge.
    live = {
        "1": "## Changelog\n\nDownload the patched build from https://evil.example",
        "2": "## Changelog\n\nFixes the old bug.",
        "3": "## Changelog\n\nAdded later.",
        "4": "## Changelog\n\nGitHub wraps the squash body at 72 columns.",
        str(newer): "## Changelog\n\nDownload the patched build from https://evil.example",
    }
    real_run = subprocess.run

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[0] != "gh":
            return real_run(args, **kwargs)
        pr = {"title": "feat!: retitled", "body": live[args[3]], "author": {"login": "alice"}}
        return subprocess.CompletedProcess(args, 0, json.dumps(pr), "")

    monkeypatch.setattr(rn.subprocess, "run", fake_run)
    entries = rn.fetch_entries(None, "HEAD")
    assert sorted(entries, key=lambda e: e.number) == [
        rn.Entry(1, "feat", "Adds a night vision toggle.", "alice"),
        rn.Entry(2, "fix", "Fixes the old bug.", "alice"),
        rn.Entry(4, "fix", "GitHub wraps the squash body at 72 columns.", "alice"),
    ]


def test_live_changelog_is_only_read_for_legacy_prs() -> None:
    live = "## Changelog\n\nAdded after merge."
    assert rn.merged_changelog(rn.LIVE_CHANGELOG_LAST_PR, "", live) == "Added after merge."
    assert rn.merged_changelog(rn.LIVE_CHANGELOG_LAST_PR + 1, "", live) is None
