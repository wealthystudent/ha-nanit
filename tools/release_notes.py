#!/usr/bin/env python3
"""Release notes from the Changelog section of each merged PR.

Every PR describes its user-facing change under a "## Changelog" heading in
its description. Release notes are assembled from those sections, so there is
no changelog file to edit or conflict on, and nothing to commit at release.

Usage:
  release_notes.py <tag>      notes for a release tag (used by release.yaml)
  release_notes.py --preview  notes for what origin/main would ship now
  release_notes.py --check    validate a PR's title and Changelog section
                              (reads PR_TITLE, PR_BODY, PR_LABELS from env)

Notes cover every PR merged since the previous stable release, so a beta
shows everything the next stable will contain.

Standard library only: it runs on a bare CI runner.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass

TITLE_RE = re.compile(
    r"^(?P<type>feat|fix|perf|refactor|docs|test|chore|ci|build|revert)"
    r"(?:\([\w./-]+\))?(?P<breaking>!)?: \S"
)
PR_REF_RE = re.compile(r"\(#(\d+)\)$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
NONE_VALUES = {"none", "n/a", "-", "no"}
USER_FACING_TYPES = {"feat", "fix", "perf"}
# #144 and #172 have their Changelog only in the PR, not in the squash commit.
# Newer PRs never read the live description: a PR merged without the section
# could gain one afterwards, unreviewed.
LIVE_CHANGELOG_LAST_PR = 172

SECTIONS = {
    "breaking": "Breaking changes",
    "feat": "Added",
    "fix": "Fixed",
    "other": "Changed",
}


@dataclass
class Entry:
    """One PR's contribution to the notes."""

    number: int
    section: str
    text: str
    author: str


def git(*args: str) -> str:
    """Run git and return stdout."""
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


def next_fence(fence: str, line: str) -> str:
    """Track Markdown code blocks: the open fence after this line, or '' outside one.

    A block closes on a bare fence of the same character, at least as long.
    """
    match = FENCE_RE.match(line)
    if not match:
        return fence
    marker, rest = match.groups()
    if not fence:
        return marker
    if marker[0] == fence[0] and len(marker) >= len(fence) and not rest.strip():
        return ""
    return fence


def section_text(body: str | None, name: str) -> str | None:
    """Return the text under the first '## <name>' heading, or None if absent.

    Headings inside fenced code blocks don't count, HTML comments (the
    template's guidance) are dropped, and the section ends at the next
    level 1 or 2 heading.
    """
    fence = ""
    collecting = False
    lines: list[str] = []
    for line in COMMENT_RE.sub("", body or "").splitlines():
        fence = next_fence(fence, line)
        heading = None if fence or FENCE_RE.match(line) else HEADING_RE.match(line)
        if collecting:
            if heading and len(heading.group(1)) <= 2:
                break
            lines.append(line)
        elif heading and len(heading.group(1)) == 2 and heading.group(2).lower() == name.lower():
            collecting = True
    return "\n".join(lines).strip() if collecting else None


def _raw_changelog(body: str | None) -> str | None:
    """Return the text under the first '## Changelog' heading, or None if absent."""
    return section_text(body, "changelog")


def changelog_state(body: str | None) -> str:
    """Classify the Changelog section: missing, empty, none (opted out) or text."""
    text = _raw_changelog(body)
    if text is None:
        return "missing"
    if not text:
        return "empty"
    if text.lower().rstrip(".!") in NONE_VALUES:
        return "none"
    return "text"


def changelog_section(body: str | None) -> str | None:
    """Return the user-facing Changelog text, or None when there is none."""
    return _raw_changelog(body) if changelog_state(body) == "text" else None


def _words(text: str | None) -> str:
    """Return text with every run of whitespace made one space."""
    return " ".join((text or "").split())


def merged_changelog(number: int, commit_body: str, live_body: str | None) -> str | None:
    """Return the Changelog text as it was merged.

    The squash commit holds the PR description from merge time, so editing the
    PR later can't change the notes. GitHub wraps that body at 72 columns, so
    the live text is kept when it only differs in whitespace. A commit with no
    Changelog section falls back to the live description only up to
    LIVE_CHANGELOG_LAST_PR; a newer one has no entry.
    """
    merged = changelog_section(commit_body)
    live = changelog_section(live_body)
    if changelog_state(commit_body) == "missing":
        return live if number <= LIVE_CHANGELOG_LAST_PR else None
    return live if _words(merged) == _words(live) else merged


def section_for(title: str) -> str:
    """Map a conventional commit title to a notes section."""
    match = TITLE_RE.match(title)
    if not match:
        return "other"
    if match.group("breaking"):
        return "breaking"
    return match.group("type") if match.group("type") in ("feat", "fix") else "other"


def format_entry(entry: Entry) -> list[str]:
    """Render an entry as bullets, each tagged with its PR number."""
    ref = f" (#{entry.number})"
    lines = entry.text.splitlines()
    if lines and lines[0].lstrip().startswith(("- ", "* ")):
        out: list[str] = []
        for line in lines:
            if line.lstrip().startswith(("- ", "* ")):
                if out:
                    out[-1] += ref
                out.append("- " + line.lstrip()[2:].strip())
            elif line.strip():
                out.append("  " + line.strip())
        out[-1] += ref
        return out
    paragraph = " ".join(line.strip() for line in lines if line.strip())
    return [f"- {paragraph}{ref}"]


def previous_stable(ref: str) -> str | None:
    """Return the newest stable tag strictly before ref, if any."""
    try:
        return git(
            "describe",
            "--tags",
            "--abbrev=0",
            "--match",
            "v[0-9]*.[0-9]*.[0-9]*",
            "--exclude",
            "*-*",
            f"{ref}^",
        )
    except subprocess.CalledProcessError:
        return None


def fetch_entries(since: str | None, ref: str) -> list[Entry]:
    """Collect entries from PRs squash-merged in (since, ref].

    The title comes from the squash commit subject and the Changelog from
    merged_changelog, so editing a PR after merge doesn't change the notes.
    """
    rev_range = f"{since}..{ref}" if since else ref
    entries: list[Entry] = []
    for line in git("log", "--format=%H %s", rev_range).splitlines():
        sha, _, subject = line.partition(" ")
        match = PR_REF_RE.search(subject)
        if not match:
            continue
        number = int(match.group(1))
        pr = json.loads(
            subprocess.run(
                ["gh", "pr", "view", str(number), "--json", "body,author"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        )
        text = merged_changelog(number, git("log", "-1", "--format=%b", sha), pr["body"])
        if text:
            entries.append(Entry(number, section_for(subject), text, pr["author"]["login"]))
    return entries


def render(entries: list[Entry], repo: str, since: str | None, ref: str) -> str:
    """Render the full notes document."""
    parts: list[str] = []
    for key, heading in SECTIONS.items():
        bullets = [
            line
            for entry in sorted(entries, key=lambda e: e.number)
            if entry.section == key
            for line in format_entry(entry)
        ]
        if bullets:
            parts.append(f"## {heading}\n\n" + "\n".join(bullets))
    if not parts:
        parts.append("No user-facing changes.")
    authors = sorted({e.author for e in entries if not e.author.startswith("app/")})
    if authors:
        parts.append("Thanks to " + ", ".join(f"@{a}" for a in authors) + ".")
    if since:
        parts.append(f"**Full changelog**: https://github.com/{repo}/compare/{since}...{ref}")
    return "\n\n".join(parts) + "\n"


def pr_errors(title: str, body: str, labels: list[str]) -> list[str]:
    """Return what is wrong with a PR's title and Changelog section."""
    release_label = next((lbl for lbl in labels if lbl.startswith("release:")), None)
    match = TITLE_RE.match(title)
    state = changelog_state(body)
    if not match:
        return [
            f"PR title {title!r} is not a conventional commit, e.g. 'fix: handle token "
            "refresh during reconnect'. It becomes the squash commit on main."
        ]
    if release_label and state != "text":
        return [
            f"The {release_label} label publishes a release, so '## Changelog' needs a "
            "user-facing entry. 'none' or an empty section is only for unlabelled PRs."
        ]
    if match.group("type") in USER_FACING_TYPES and state in ("missing", "empty"):
        return [
            "feat/fix/perf PRs need the '## Changelog' section filled in: one or more "
            "user-facing sentences, or 'none' if users won't notice the change."
        ]
    return []


def check_pr() -> int:
    """Validate the PR in the environment; print problems, return exit code."""
    errors = pr_errors(
        os.environ.get("PR_TITLE", ""),
        os.environ.get("PR_BODY", ""),
        json.loads(os.environ.get("PR_LABELS", "[]")),
    )
    for error in errors:
        print(f"::error::{error}")
    if not errors:
        print("PR title and changelog look good.")
    return 1 if errors else 0


def main(argv: list[str]) -> int:
    """Entry point."""
    if argv == ["--check"]:
        return check_pr()
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    repo = (
        os.environ.get("GITHUB_REPOSITORY")
        or subprocess.run(
            ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    )
    ref = "origin/main" if argv[0] == "--preview" else argv[0]
    since = previous_stable(ref)
    shown_ref = "main" if argv[0] == "--preview" else ref
    print(render(fetch_entries(since, ref), repo, since, shown_ref), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
