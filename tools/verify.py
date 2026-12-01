#!/usr/bin/env python3
"""One verification for every contribution, by people and agents alike.

Usage:
  verify.py                     everything before a PR: CI's checks, the branch and
                                the PR; prints the receipt for "How I tested this"
  verify.py branch              only the branch and PR checks (seconds, no tests)
  verify.py areas [--markdown]  what a change in each part of the repo must show
  verify.py commit-msg <file>   git commit-msg hook: conventional subject, no AI co-author
  verify.py pre-push <remote> <url>
                                git pre-push hook: no push to main, every commit signed
  verify.py install-hooks       install that hook (`just setup` does)
  verify.py pr                  CI (PR Metadata): title, changelog, testing section and
                                commit signatures (reads PR_* and GH_TOKEN from env)

What each area needs lives in tools/verify-areas.toml; docs/VERIFYING.md
explains the whole flow.

Standard library only: the git hooks and CI run it without the project's
environment.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_notes

ROOT = Path(__file__).resolve().parents[1]
AREAS_FILE = ROOT / "tools" / "verify-areas.toml"
BUNDLE = Path("custom_components/nanit/frontend/nanit-card.js")
UPSTREAM_RE = re.compile(r"[:/]wealthystudent/ha-nanit(\.git)?/?$", re.I)
BRANCH_RE = re.compile(r"^(feat|fix|perf|refactor|docs|test|chore|ci|build|revert)/\S")
EXEMPT_SUBJECT_PREFIXES = ("fixup! ", "squash! ", "amend! ", "Merge ", 'Revert "')
# AI tools by the full identity they sign co-author trailers with, so a
# person called Devin, or one with an OpenAI address, is never mistaken for one.
AI_EMAILS = {
    "noreply@anthropic.com",
    "cursoragent@cursor.com",
    "noreply@aider.chat",
    "clio-agent@sisyphuslabs.ai",
}
AI_GITHUB_LOGINS = {
    "copilot",
    "copilot-swe-agent[bot]",
    "claude[bot]",
    "chatgpt-codex-connector[bot]",
    "devin-ai-integration[bot]",
    "google-labs-jules[bot]",
    "gemini-code-assist[bot]",
    "cursor[bot]",
}
GITHUB_NOREPLY_RE = re.compile(r"^(?:\d+\+)?(.+)@users\.noreply\.github\.com$", re.I)
# "Claude Opus 5" and "Claude Sonnet 4.5" are how Claude signs with its model name.
AI_NAME_RE = re.compile(
    r"^(?:claude(?: code| (?:opus|sonnet|haiku|fable)(?: [\d.]+)?)?|(?:github )?copilot|codex"
    r"|chatgpt|cursor agent|aider \(.*\)|sisyphus)$",
    re.I,
)
AI_TOOLS = r"\b(?:claude|copilot|codex|chatgpt|gemini|cursor|aider|devin|jules|windsurf)\b"
TRAILER_RE = re.compile(r"^co-authored-by:\s*(.*?)\s*(<[^>]*>)?\s*$", re.I)
# Only footer lines, never the subject: "docs: explain logs generated with
# Cursor" is fine, "Generated with [Claude Code](...)" in a footer is not.
AI_GENERATED_RE = re.compile(
    rf"^\W*(?:generated (?:with|by)\b.*{AI_TOOLS}|ultraworked with\b.*\bsisyphus\b)", re.I
)
RECEIPT_RE = re.compile(r"^ha-nanit verify ([0-9a-f]{7,40})\b")
# "Live test: ..." on one line, also as a bullet, quote or bold label. A
# "### Live test" heading takes the lines under it instead.
LIVE_RE = re.compile(r"^[-*_>#\s]*live test[*_ \t]*:[*_ \t]*(.*)$", re.I | re.M)
LIVE_HEADING_RE = re.compile(r"^#+[ \t]*live test[ \t]*:?[ \t]*$", re.I | re.M)
# PRs opened before the testing and AI use sections existed keep the old
# title and changelog check; signatures and AI credit apply to all.
LEGACY_LAST_PR = 226
SIGNING_DOCS = "CONTRIBUTING.md#signed-commits"
STATUS_ORDER = ("fail", "warn", "ci", "skip", "pass")


@dataclass
class Check:
    """One line of the receipt."""

    status: str  # pass, fail, warn, skip (not needed here), ci (left to CI)
    name: str
    detail: str
    fix: str = ""


@dataclass
class Area:
    """A part of the repo and what a change to it must show."""

    name: str
    title: str
    paths: list[str]
    live: str
    hardware: str
    fallback: bool = False
    files: list[str] = field(default_factory=list)


# ─── Helpers ──────────────────────────────────────────────────────────


def run(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Run a command, capturing stdout and stderr together."""
    return subprocess.run(
        args, cwd=cwd or ROOT, capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL
    )


def git(*args: str) -> str:
    """Run git and return stdout, or raise on failure."""
    result = run("git", *args)
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout.strip()


def git_status() -> str:
    """`git status --porcelain`, keeping the status column of its first line."""
    result = run("git", "status", "--porcelain", "--untracked-files=normal")
    if result.returncode != 0:
        raise RuntimeError(f"git status: {result.stderr.strip()}")
    return result.stdout.rstrip()


def upstream_remote() -> str:
    """The remote that points at wealthystudent/ha-nanit (origin, or upstream in a fork)."""
    for line in git("remote", "-v").splitlines():
        name, url, *_ = line.split()
        if UPSTREAM_RE.search(url):
            return name
    return "origin"


def is_signed(sha: str) -> bool:
    """Whether a commit carries a signature. GitHub decides if it is valid."""
    header = git("cat-file", "commit", sha).split("\n\n", 1)[0]
    return any(line.startswith("gpgsig") for line in header.splitlines())


def is_ai_identity(name: str, email: str) -> bool:
    """Whether a co-author is a known AI tool, by its exact name or address."""
    login = GITHUB_NOREPLY_RE.match(email)
    return bool(
        AI_NAME_RE.match(name)
        or email.lower() in AI_EMAILS
        or (login and login.group(1).lower() in AI_GITHUB_LOGINS)
    )


def ai_attribution(message: str) -> str | None:
    """Return the line that credits an AI tool, if any."""
    for line in message.splitlines()[1:]:
        trailer = TRAILER_RE.match(line.strip())
        if trailer and is_ai_identity(trailer.group(1), (trailer.group(2) or "").strip("<>")):
            return line.strip()
        if AI_GENERATED_RE.match(line):
            return line.strip()
    return None


def subject_error(subject: str) -> str | None:
    """Explain what is wrong with a commit subject, or None if it is fine."""
    if subject.startswith(EXEMPT_SUBJECT_PREFIXES):
        return None
    if not release_notes.TITLE_RE.match(subject):
        return (
            f"{subject!r} is not a conventional commit. Use '<type>: <what it does>', "
            "imperative and lowercase, e.g. 'fix: handle token refresh during reconnect'."
        )
    return None


def sign_fix(base_ref: str) -> str:
    """How to sign the commits of a branch you already pushed."""
    base = f'"$(git merge-base HEAD {base_ref})"'
    return (
        f"Set up signing ({SIGNING_DOCS}), start from a clean tree, then sign the branch again.\n"
        f"With no merge commits (git log --merges {base_ref}..HEAD), sign each in place:\n"
        f"  git rebase --force-rebase --gpg-sign {base} && git push --force-with-lease\n"
        "With merge commits, a rebase drops them, so squash into one signed commit:\n"
        f"  git reset --soft {base} && git commit -S && git push --force-with-lease"
    )


# ─── Areas ────────────────────────────────────────────────────────────


def load_areas() -> list[Area]:
    """Read tools/verify-areas.toml."""
    data = tomllib.loads(AREAS_FILE.read_text())
    return [Area(**entry) for entry in data["area"]]


def areas_for(files: Iterable[str]) -> tuple[list[Area], list[str]]:
    """Group changed files by area; return the touched areas and unmapped files."""
    areas = load_areas()
    unmapped: list[str] = []
    for path in files:
        matched = [
            a
            for a in areas
            if not a.fallback and any(fnmatch.fnmatchcase(path, p) for p in a.paths)
        ] or [a for a in areas if a.fallback and any(fnmatch.fnmatchcase(path, p) for p in a.paths)]
        for area in matched:
            area.files.append(path)
        if not matched:
            unmapped.append(path)
    return [a for a in areas if a.files], unmapped


def areas_markdown() -> str:
    """The areas as the table in docs/VERIFYING.md."""
    lines = [
        "| Area | Needs | Live test must show |",
        "|------|-------|---------------------|",
    ]
    for area in load_areas():
        lines.append(f"| {area.title} (`{area.name}`) | {area.hardware} | {area.live} |")
    return "\n".join(lines) + "\n"


def needs_text(areas: list[Area], unmapped: list[str]) -> str:
    """What the PR's Live test must cover for these areas."""
    lines = []
    for area in areas:
        lines.append(f"- {area.title} [{area.hardware}]: {area.live}")
    if unmapped:
        lines.append(
            f"- Not in any area ({', '.join(unmapped)}): say how you verified it, and add "
            "the path to tools/verify-areas.toml."
        )
    return "\n".join(lines)


# ─── PR description ───────────────────────────────────────────────────


def split_fences(text: str) -> tuple[str, list[list[str]]]:
    """Split Markdown into the text outside code blocks and each closed block's lines.

    An unclosed block runs to the end and doesn't count as a block.
    """
    outside: list[str] = []
    blocks: list[list[str]] = []
    fence = ""
    current: list[str] = []
    for line in text.splitlines():
        after = release_notes.next_fence(fence, line)
        if not fence and after:
            current = []
        elif fence and not after:
            blocks.append(current)
        elif fence:
            current.append(line)
        else:
            outside.append(line)
        fence = after
    return "\n".join(outside), blocks


def live_text(testing: str) -> str:
    """The text after 'Live test:', or under a 'Live test' heading, outside code blocks."""
    outside = split_fences(testing)[0]
    if heading := LIVE_HEADING_RE.search(outside):
        rest = outside[heading.end() :]
        # Only a real heading up to ### ends it: "#212 ..." or a "#### Setup" is part of it.
        return re.split(r"^#{1,3}(?:[ \t]|$)", rest, maxsplit=1, flags=re.M)[0].strip()
    match = LIVE_RE.search(outside)
    return match.group(1).strip() if match else ""


def receipt_block(testing: str) -> tuple[str, list[str]] | None:
    """The receipt's commit and its lines: a closed code block that starts with it."""
    for block in split_fences(testing)[1]:
        lines = [line.strip() for line in block if line.strip()]
        if lines and (match := RECEIPT_RE.match(lines[0])):
            return match.group(1), lines
    return None


def pr_body_problems(
    title: str,
    body: str,
    labels: list[str],
    author: str,
    shas: list[str],
    *,
    new_receipt: bool = False,
    number: int = 0,
) -> tuple[list[str], list[str]]:
    """Check a PR's title and description. Return (errors, warnings).

    shas are the PR's commits, oldest first, so the last is its head. A
    missing receipt, or one for another commit, only warns: CI runs the same
    checks on the head, and a web edit or a rebase shouldn't need a local
    setup. With new_receipt (`just verify`, which prints the replacement) a
    receipt that didn't pass only warns too. Bots, and PR number up to
    LEGACY_LAST_PR, only get the title and changelog check.
    """
    errors = release_notes.pr_errors(title, body, labels)
    warnings: list[str] = []
    if author.endswith("[bot]") or 0 < number <= LEGACY_LAST_PR:
        return errors, warnings

    if not release_notes.section_text(body, "AI use"):
        errors.append(
            "'## AI use' is missing or empty. Write 'none', or the tool and how you used it "
            "('assisted' or 'generated and reviewed')."
        )

    testing = release_notes.section_text(body, "How I tested this")
    if testing is None:
        errors.append("The description has no '## How I tested this' section. Use the PR template.")
        return errors, warnings

    if not live_text(testing):
        errors.append(
            "'### Live test' under '## How I tested this' is empty. Say what you ran against a "
            "real Home Assistant and what you saw, or write 'not tested live' and why. "
            "`just verify` lists what this change needs."
        )

    receipt_problems: list[str] = []  # warnings in CI, except a receipt that didn't pass
    found = receipt_block(testing)
    if not found:
        receipt_problems.append(
            "'## How I tested this' has no `just verify` receipt. Run `just verify` on the "
            "PR's head and paste the block it prints, unchanged."
        )
    else:
        sha, lines = found
        if shas and not any(s.startswith(sha) for s in shas):
            receipt_problems.append(
                f"The receipt is for commit {sha}, which is not in this PR. Run `just verify` "
                "on the PR's head and paste the new receipt."
            )
        elif shas and not shas[-1].startswith(sha):
            warnings.append(
                f"The receipt is for {sha}, an older commit of this PR. Run `just verify` "
                "again and replace it when the change is done."
            )
        if [line for line in lines if line.startswith("result:")] != ["result: pass"]:
            failed = "The receipt doesn't say 'result: pass'. Fix what failed and run it again."
            if new_receipt:
                receipt_problems.append(failed)
            else:
                errors.append(failed)
    if not new_receipt:
        warnings += receipt_problems
    else:
        warnings += [f"{p} (replace it with the receipt below)" for p in receipt_problems]
    return errors, warnings


# ─── Branch checks ────────────────────────────────────────────────────


def branch_checks(base_ref: str, commits: list[str], dirty: str) -> list[Check]:
    """Checks on the commits and git setup, shared by `verify` and `verify branch`.

    dirty is `git status --porcelain` from before any check ran.
    """
    checks: list[Check] = []

    if dirty:
        files = dirty.splitlines()
        listed = "\n".join(f"  {f}" for f in files[:20])
        if len(files) > 20:
            listed += f"\n  and {len(files) - 20} more"
        checks.append(
            Check(
                "fail",
                "tree",
                f"{len(files)} uncommitted or untracked files\n{listed}",
                "Check each file before you commit it: the receipt must describe exactly what "
                "you push. Delete or .gitignore what doesn't belong, and never commit local "
                "data such as dev/ha-config/ or .nanit-session, which hold tokens.",
            )
        )
    else:
        checks.append(Check("pass", "tree", "clean, so the receipt matches HEAD"))

    if not commits:
        checks.append(
            Check(
                "fail",
                "commits",
                f"no commits on top of {base_ref}",
                "Work on a branch: git switch -c fix/<what-it-fixes>",
            )
        )
        return checks

    unsigned, ai_lines, bad_subjects = [], [], []
    for sha in commits:
        message = git("log", "-1", "--format=%B", sha)
        subject = message.splitlines()[0] if message else ""
        if not is_signed(sha):
            unsigned.append(f"{sha[:8]} {subject}")
        if line := ai_attribution(message):
            ai_lines.append(f"{sha[:8]}: {line}")
        if subject_error(subject):
            bad_subjects.append(f"{sha[:8]} {subject}")

    n = len(commits)
    if unsigned:
        checks.append(
            Check(
                "fail",
                "signed",
                f"{len(unsigned)} of {n} commits unsigned: " + "; ".join(unsigned),
                sign_fix(base_ref) + "\nmain only accepts PRs whose commits are all signed.",
            )
        )
    else:
        checks.append(Check("pass", "signed", f"all {n} commits signed"))
    if ai_lines:
        checks.append(
            Check(
                "fail",
                "credit",
                "AI attribution in " + "; ".join(ai_lines),
                "Remove AI co-author trailers and 'generated with' lines (git rebase -i, "
                "reword). Say how you used AI in the PR description instead.",
            )
        )
    else:
        checks.append(Check("pass", "credit", "no AI co-author trailers"))
    if bad_subjects:
        checks.append(
            Check(
                "warn",
                "messages",
                "not conventional: " + "; ".join(bad_subjects),
                "Only the PR title reaches main, but keep commits '<type>: <what>' for review.",
            )
        )
    else:
        checks.append(Check("pass", "messages", "conventional commit subjects"))

    branch = git("rev-parse", "--abbrev-ref", "HEAD")
    if not BRANCH_RE.match(branch):
        checks.append(
            Check(
                "warn",
                "branch",
                f"{branch!r} has no type prefix",
                "Name branches feat/, fix/, refactor/, docs/, test/ or chore/ + a description.",
            )
        )

    if git_config("commit.gpgsign") != "true":
        checks.append(
            Check(
                "warn",
                "signing",
                "commit.gpgsign is off, so your next commits won't be signed",
                f"Set up signing: {SIGNING_DOCS}",
            )
        )

    hooks = Path(git("rev-parse", "--git-path", "hooks"))
    if not hooks.is_absolute():
        hooks = ROOT / hooks
    missing = [h for h in ("commit-msg", "pre-push") if not (hooks / h).exists()]
    if "pre-push" not in missing and "verify.py" not in (hooks / "pre-push").read_text():
        missing.append("pre-push (not ours)")
    if missing:
        checks.append(
            Check(
                "warn",
                "hooks",
                f"git hooks missing: {', '.join(missing)}",
                "Run `just setup` to install them.",
            )
        )
    return checks


def git_config(key: str) -> str:
    """A git config value, or '' when unset."""
    return run("git", "config", "--get", key).stdout.strip()


def pr_check(commits: list[str], *, full: bool) -> list[Check]:
    """Check the open PR of this branch, if there is one and gh can see it.

    A full run prints a new receipt, so the old one only gets a warning there.
    """
    if not shutil.which("gh"):
        return [Check("skip", "pr", "gh not installed; CI checks the description")]
    result = run("gh", "pr", "view", "--json", "number,title,body,labels,author,headRefOid,state")
    if result.returncode != 0:
        return [Check("skip", "pr", "no PR for this branch yet; run again after opening it")]
    pr = json.loads(result.stdout)
    if pr["state"] != "OPEN":
        return [Check("skip", "pr", f"#{pr['number']} is {pr['state'].lower()}")]
    errors, warnings = pr_body_problems(
        pr["title"],
        pr["body"] or "",
        [label["name"] for label in pr["labels"]],
        pr["author"]["login"],
        commits,
        new_receipt=full,
        number=pr["number"],
    )
    head = git("rev-parse", "HEAD")
    if pr["headRefOid"] != head:
        warnings.append(
            f"#{pr['number']} is at {pr['headRefOid'][:12]}, you are at {head[:12]}: push."
        )
    if errors:
        return [Check("fail", "pr", f"#{pr['number']}: " + " ".join(errors), " ".join(warnings))]
    if warnings:
        return [Check("warn", "pr", f"#{pr['number']}: " + " ".join(warnings))]
    return [Check("pass", "pr", f"#{pr['number']} title, changelog and testing section")]


# ─── Code checks (what CI runs) ───────────────────────────────────────


def _tail(output: str, lines: int = 40) -> str:
    return "\n".join(output.strip().splitlines()[-lines:])


def code_checks(areas: list[Area], *, clean: bool) -> list[Check]:
    """Run what CI runs, as far as this machine can.

    The card check compares against HEAD, so it only runs on a clean tree.
    """
    checks: list[Check] = []
    touched = {a.name for a in areas}

    lock = run("uv", "lock", "--check")
    checks.append(
        Check("pass", "lock", "uv.lock matches pyproject.toml")
        if lock.returncode == 0
        else Check("fail", "lock", "uv.lock is out of date", "Run `uv lock` and commit it.")
    )

    lint = [
        run("uv", "run", "ruff", "check", "."),
        run("uv", "run", "ruff", "format", "--check", "."),
    ]
    failed = [r for r in lint if r.returncode != 0]
    checks.append(
        Check("fail", "lint", _tail(failed[0].stdout + failed[0].stderr), "Run `just fix`.")
        if failed
        else Check("pass", "lint", "ruff check and format")
    )

    mypy = run("uv", "run", "mypy")
    checks.append(
        Check("pass", "types", "mypy strict")
        if mypy.returncode == 0
        else Check("fail", "types", _tail(mypy.stdout), "Fix the types; never `# type: ignore`.")
    )

    tests = run(
        "uv", "run", "pytest", "tests/unit/", "-q", "-p", "no:cacheprovider",
        "--cov=custom_components/nanit", "--cov-fail-under=80",
    )  # fmt: skip
    out = tests.stdout + tests.stderr
    passed = re.findall(r"(\d+) passed", out)
    coverage = re.search(r"Total coverage: ([\d.]+)%", out)
    summary = f"integration {passed[-1] if passed else '?'} passed"
    if coverage:
        summary += f", {float(coverage.group(1)):.1f}% coverage"
    checks.append(
        Check("pass", "tests", summary)
        if tests.returncode == 0
        else Check("fail", "tests", _tail(out), "Fix the failing tests (coverage floor is 80%).")
    )

    lib = run("uv", "run", "pytest", "packages/aionanit/tests/", "-q", "-p", "no:cacheprovider")
    out = lib.stdout + lib.stderr
    passed = re.findall(r"(\d+) passed", out)
    checks.append(
        Check("pass", "library", f"aionanit {passed[-1] if passed else '?'} passed")
        if lib.returncode == 0
        else Check("fail", "library", _tail(out), "Fix the failing aionanit tests.")
    )

    e2e = run("uv", "run", "pytest", "tests/e2e/", "-q", "-p", "no:cacheprovider")
    out = e2e.stdout + e2e.stderr
    passed = re.findall(r"(\d+) passed", out)
    checks.append(
        Check("pass", "e2e", f"simulated Nanit {passed[-1] if passed else '?'} passed")
        if e2e.returncode == 0
        else Check("fail", "e2e", _tail(out), "Fix the failing end-to-end tests.")
    )

    checks.append(card_check("card" in touched, clean=clean))
    checks.append(protobuf_check("protobuf" in touched or "sound-light" in touched))
    checks.append(Check("ci", "ci-only", "hassfest and workflow lint run in CI only"))
    return checks


def card_check(touched: bool, *, clean: bool) -> Check:
    """Build the card into a scratch file and compare it with the committed bundle."""
    if not touched:
        return Check("skip", "card", "card not touched")
    if not clean:
        return Check("fail", "card", "not checked: commit your changes first")
    if not shutil.which("npm"):
        return Check("fail", "card", "npm not found", "Install Node.js 24 (frontend/.nvmrc).")
    frontend = ROOT / "frontend"
    # A scratch file next to the bundle (the TypeScript plugin wants the output
    # inside its outDir), so the committed bundle is never touched.
    fd, name = tempfile.mkstemp(prefix=".verify-", suffix=".js", dir=ROOT / BUNDLE.parent)
    os.close(fd)
    built = Path(name)
    try:
        for step in (
            ("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"),
            ("npm", "run", "build", "--", "--file", str(built)),
        ):
            result = run(*step, cwd=frontend)
            if result.returncode != 0:
                return Check("fail", "card", _tail(result.stdout + result.stderr), "Fix the build.")
        committed = subprocess.run(
            ["git", "show", f"HEAD:{BUNDLE}"], cwd=ROOT, capture_output=True, check=False
        ).stdout
        if built.read_bytes() != committed:
            return Check(
                "fail",
                "card",
                "nanit-card.js doesn't match frontend/src",
                "Run `just card` and commit.",
            )
        tests = subprocess.run(
            ("node", "--test", "--test-timeout=60000", "--test-reporter=spec", "test/*.test.mjs"),
            cwd=frontend,
            env={**os.environ, "NANIT_CARD_BUNDLE": str(built)},
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        if tests.returncode != 0:
            return Check(
                "fail", "card", _tail(tests.stdout + tests.stderr), "Fix the failing card tests."
            )
    finally:
        built.unlink(missing_ok=True)
    wanted = (frontend / ".nvmrc").read_text().strip().lstrip("v").split(".")[0]
    have = run("node", "--version").stdout.strip().lstrip("v").split(".")[0]
    note = "" if wanted == have else f" (built with Node {have}, CI uses {wanted})"
    passed = re.findall(r"^\u2139 pass (\d+)", tests.stdout, re.M)
    return Check(
        "pass",
        "card",
        f"bundle matches frontend/src, {passed[-1] if passed else '?'} card tests passed" + note,
    )


def protobuf_check(touched: bool) -> Check:
    """Regenerate both protobuf modules in a scratch folder and compare, like CI."""
    if not touched:
        return Check("skip", "protobuf", "no protobuf change")
    # Resolve protoc as generate_proto.py does, so both modules use the same one.
    protoc = shutil.which(os.environ.get("PROTOC") or "protoc")
    version = run(protoc, "--version") if protoc else None
    if not protoc or not version or "29.5" not in version.stdout:
        return Check("ci", "protobuf", "protoc 29.5 not found here; CI's drift check runs it")
    sl = ROOT / "custom_components" / "nanit" / "aionanit_sl"
    camera = ROOT / "packages" / "aionanit" / "aionanit" / "proto"
    with tempfile.TemporaryDirectory() as out:
        # nanit_pb2.pyi is maintained by hand (see generate_proto.py), so it isn't compared.
        for command in (
            (
                protoc,
                f"--python_out={out}",
                f"--pyi_out={out}",
                f"--proto_path={sl}",
                str(sl / "sound_light.proto"),
            ),
            ("uv", "run", "python", "packages/aionanit/scripts/generate_proto.py", "--out", out),
        ):
            result = run(*command)
            if result.returncode != 0:
                return Check(
                    "fail",
                    "protobuf",
                    _tail(result.stdout + result.stderr),
                    "Fix what the output names: the .proto, or protoc 29.5 and ruff for"
                    " generate_proto.py.",
                )
        stale = [
            path.name
            for path in (
                sl / "sound_light_pb2.py",
                sl / "sound_light_pb2.pyi",
                camera / "nanit_pb2.py",
            )
            if not path.exists() or path.read_bytes() != (Path(out) / path.name).read_bytes()
        ]
    if stale:
        return Check(
            "fail",
            "protobuf",
            f"{', '.join(stale)} doesn't match the .proto",
            "Regenerate with protoc 29.5 (generate_proto.py for nanit_pb2.py).",
        )
    return Check("pass", "protobuf", "generated code matches the .proto")


def versions() -> str:
    """Tool versions for the receipt."""
    uv = run("uv", "--version").stdout.split()[1:2]
    py = run("uv", "run", "python", "-c", "import platform; print(platform.python_version())")
    ha = run(
        "uv", "run", "python", "-c",
        "from homeassistant.const import __version__; print(__version__)",
    )  # fmt: skip
    parts = [f"uv {uv[0] if uv else '?'}", f"Python {py.stdout.strip() or '?'}"]
    parts.append(f"Home Assistant {ha.stdout.strip() or '?'}")
    parts.append(sys.platform)
    return " · ".join(parts)


# ─── Commands ─────────────────────────────────────────────────────────


def context() -> tuple[str, str, list[str], list[str]]:
    """Return (base ref, merge base, commits oldest first, changed files)."""
    remote = upstream_remote()
    base_ref = f"{remote}/main"
    run("git", "fetch", "--quiet", remote, "main")
    merge_base = git("merge-base", base_ref, "HEAD")
    commits = git("rev-list", "--reverse", f"{merge_base}..HEAD").split()
    files = git("diff", "--name-only", f"{merge_base}...HEAD").split()
    return base_ref, merge_base, commits, files


def print_checks(checks: list[Check]) -> None:
    for check in checks:
        detail = check.detail if "\n" not in check.detail else check.detail.splitlines()[0]
        print(f"  {check.status:<5} {check.name:<9} {detail}")


def print_fixes(checks: list[Check]) -> None:
    problems = [c for c in checks if c.status in ("fail", "warn") and (c.fix or "\n" in c.detail)]
    if not problems:
        return
    print("\nTo fix:")
    for check in problems:
        print(f"\n[{check.status}] {check.name}")
        if "\n" in check.detail:
            print(check.detail)
        if check.fix:
            print(check.fix)


def cmd_verify(*, full: bool) -> int:
    base_ref, merge_base, commits, files = context()
    areas, unmapped = areas_for(files)
    dirty = git_status()
    checks = code_checks(areas, clean=not dirty) if full else []
    checks += branch_checks(base_ref, commits, dirty)
    checks += pr_check(commits, full=full)
    result = "fail" if any(c.status == "fail" for c in checks) else "pass"

    head = git("rev-parse", "HEAD")
    branch = git("rev-parse", "--abbrev-ref", "HEAD")
    if full:
        print("Paste this block, unchanged, into '## How I tested this':\n")
        print("```text")
        print(
            f"ha-nanit verify {head[:12]} on {branch} "
            f"({len(commits)} commits on {base_ref} {merge_base[:8]})"
        )
    else:
        print(f"Branch checks for {head[:12]} on {branch} (no receipt: run `just verify`)")
    print_checks(checks)
    print(f"areas: {', '.join(a.name for a in areas) or 'none'}")
    if full:
        print(f"result: {result}")
        print(versions())
        print("```")
    print("\nLive test: what this change must show (write it under '### Live test'):")
    print(needs_text(areas, unmapped) or "- Nothing beyond the checks above.")
    print_fixes(checks)
    return 0 if result == "pass" else 1


def cmd_commit_msg(path: str) -> int:
    lines = [ln for ln in Path(path).read_text().splitlines() if not ln.startswith("#")]
    message = "\n".join(lines).strip()
    if not message:
        return 0
    problems = []
    if error := subject_error(message.splitlines()[0]):
        problems.append(error)
    if line := ai_attribution(message):
        problems.append(
            f"{line!r} credits an AI tool. ha-nanit commits carry no AI co-author trailers or "
            "'generated with' lines; say how you used AI in the PR description instead."
        )
    for problem in problems:
        print(f"commit-msg: {problem}", file=sys.stderr)
    if problems:
        print(f"Your message is kept in {path}; fix it and commit again.", file=sys.stderr)
    return 1 if problems else 0


PRE_PUSH_HOOK = """#!/bin/sh
# Installed by `just setup`: every commit you push is signed, and nothing goes to
# main on wealthystudent/ha-nanit (tools/verify.py).
# Your own pre-push hook can live next to this one as pre-push.local; it runs
# after, with the same input.
input=$(mktemp) || exit 1
trap 'rm -f "$input"' EXIT
cat > "$input" || exit 1
if [ -f tools/verify.py ]; then  # not on branches from before the hook existed
  uv run --frozen --only-group lint python tools/verify.py pre-push "$@" < "$input" || exit 1
fi
own="$(dirname "$0")/pre-push.local"
if [ -x "$own" ]; then
  "$own" "$@" < "$input" || exit 1
fi
exit 0
"""


def cmd_install_hooks() -> int:
    """Install the native pre-push hook, which needs every ref git pushes."""
    hooks_path = run("git", "config", "--get", "core.hooksPath").stdout.strip()
    if hooks_path:
        print(
            f"core.hooksPath is set ({hooks_path}), so a hook there would run for every repo "
            "that uses it, and nothing was installed. Unset it and run `just setup` again, or "
            "run `just verify branch` before you push; CI checks the signatures either way."
        )
        return 1
    hooks = Path(git("rev-parse", "--git-path", "hooks"))
    hook = (hooks if hooks.is_absolute() else ROOT / hooks) / "pre-push"
    if hook.exists():
        text = hook.read_text()
        ours = "Installed by `just setup`" in text
        generated = "File generated by pre-commit" in text
        if not ours and "verify.py pre-push" in text:
            return 0  # your own hook already calls it
        if not ours and (not generated or (hook.parent / "pre-push.legacy").exists()):
            print(
                f"{hook} is your own hook, so it stays. Rename it to pre-push.local and run "
                "`just setup` again: ours then runs it after, with the same input."
            )
            return 1
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(PRE_PUSH_HOOK)
    hook.chmod(0o755)
    return 0


def cmd_pre_push(remote: str, updates: Iterable[str], url: str = "") -> int:
    """Git pre-push hook: no push to main here, every pushed commit signed, no AI credit.

    updates are git's stdin lines: <local ref> <local sha> <remote ref> <remote sha>.
    url is where the push goes; main is only off limits on wealthystudent/ha-nanit,
    so syncing a fork's own main still works.
    """
    refs = [p for p in (line.split() for line in updates) if len(p) == 4]
    # Without a url (an older hook of your own), a remote that is itself a url still counts.
    to_upstream = UPSTREAM_RE.search(url or remote) or (not url and remote == upstream_remote())
    if to_upstream and any(p[2] == "refs/heads/main" for p in refs):
        print(
            f"pre-push: never push to main on {remote}; push a branch and open a PR.",
            file=sys.stderr,
        )
        return 1
    pushed = [p for p in refs if set(p[1]) != {"0"}]
    if not pushed:  # only deletions, or nothing to send
        return 0
    upstream = upstream_remote()
    base_ref = f"{upstream}/main"
    if not _exists(base_ref):
        print(
            f"pre-push: {base_ref} is missing, so there is no way to tell which commits are "
            f"new. Run `git fetch {upstream} main:refs/remotes/{upstream}/main` and push again.",
            file=sys.stderr,
        )
        return 1
    not_main = ["^" + base_ref]
    commits: list[str] = []
    for parts in pushed:
        local, theirs = parts[1], parts[3]
        # A new branch, or their tip isn't here: everything not on main.
        known = set(theirs) != {"0"} and _exists(theirs)
        commits += git("rev-list", *not_main, f"^{theirs}" if known else local, local).split()
    commits = list(dict.fromkeys(commits))
    unsigned = [c for c in commits if not is_signed(c)]
    credited = [c for c in commits if ai_attribution(git("log", "-1", "--format=%B", c))]
    for sha in unsigned:
        print(f"pre-push: {git('log', '-1', '--format=%h %s', sha)} is not signed", file=sys.stderr)
    for sha in credited:
        print(
            f"pre-push: {git('log', '-1', '--format=%h %s', sha)} credits an AI tool",
            file=sys.stderr,
        )
    if unsigned:
        print(sign_fix(base_ref), file=sys.stderr)
    return 1 if unsigned or credited else 0


def _exists(rev: str) -> bool:
    return run("git", "rev-parse", "--verify", "-q", f"{rev}^{{commit}}").returncode == 0


def _api(url: str, token: str) -> object:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


SIGNATURE_HINTS = {
    "unsigned": "it isn't signed",
    "unknown_key": "its key isn't on the author's GitHub account as a signing key",
    "no_user": "its email isn't on any GitHub account",
    "unverified_email": "its email isn't verified on the author's GitHub account",
    "bad_email": "its email doesn't match the signing key",
    "expired_key": "its key has expired",
}


def cmd_pr() -> int:
    """PR Metadata in CI. Everything comes from the event, via env."""
    env = os.environ
    repo, number, token = env["GITHUB_REPOSITORY"], env["PR_NUMBER"], env["GH_TOKEN"]
    base = f"https://api.github.com/repos/{repo}/pulls/{number}"
    commits: list[dict[str, object]] = []
    for page in range(1, 4):  # GitHub lists at most 250 commits
        batch = _api(f"{base}/commits?per_page=100&page={page}", token)
        assert isinstance(batch, list)
        commits += batch
        if len(batch) < 100:
            break
    files: list[str] = []
    for page in range(1, 31):
        batch = _api(f"{base}/files?per_page=100&page={page}", token)
        assert isinstance(batch, list)
        files += [f["filename"] for f in batch]
        if len(batch) < 100:
            break

    expected = int(env.get("PR_COMMITS") or 0)
    title, body = env.get("PR_TITLE", ""), env.get("PR_BODY", "")
    labels = json.loads(env.get("PR_LABELS", "[]"))
    errors, warnings = pr_body_problems(
        title,
        body,
        labels,
        env.get("PR_AUTHOR", ""),
        [str(c["sha"]) for c in commits],
        number=int(number),
    )
    if int(number) <= LEGACY_LAST_PR:
        print(f"#{number} is from before the testing and AI use sections, so they're optional.")
    head_sha = env.get("PR_HEAD_SHA", "")
    if head_sha and (not commits or commits[-1]["sha"] != head_sha):
        errors.append(
            f"The PR moved to a new head while this ran (expected {head_sha[:8]}). "
            "Re-run the check."
        )
    if expected > len(commits):
        errors.append(
            f"GitHub listed only {len(commits)} of this PR's {expected} commits, so not all "
            "signatures could be checked. Squash the branch into fewer commits."
        )
    unverified = []
    for c in commits:
        commit = c["commit"]
        assert isinstance(commit, dict)
        verification = commit["verification"]
        subject = str(commit["message"]).splitlines()[0]
        if not verification["verified"]:
            reason = SIGNATURE_HINTS.get(verification["reason"], verification["reason"])
            unverified.append(f"{str(c['sha'])[:8]} {subject!r}: {reason}")
        if line := ai_attribution(str(commit["message"])):
            errors.append(f"Commit {str(c['sha'])[:8]} credits an AI tool ({line!r}). Remove it.")
    if unverified:
        errors.append(
            f"main only accepts signed commits, and {len(unverified)} of {len(commits)} here "
            "aren't verified by GitHub: "
            + "; ".join(unverified[:5])
            + (f"; and {len(unverified) - 5} more" if len(unverified) > 5 else "")
            + f". See {SIGNING_DOCS} "
            "for setup and how to sign a branch you already pushed (`just verify branch` checks it "
            "locally)."
        )

    areas, unmapped = areas_for(files)
    if summary := env.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as out:
            out.write("### What this PR must show under Live test\n\n")
            out.write((needs_text(areas, unmapped) or "Nothing beyond CI.") + "\n")
    for warning in warnings:
        print(f"::warning::{warning}")
    for error in errors:
        print(f"::error::{error}")
    if not errors:
        print("Title, changelog, testing section and commit signatures look good.")
    print("\nAreas this PR touches: " + (", ".join(a.name for a in areas) or "none"))
    print(needs_text(areas, unmapped))
    return 1 if errors else 0


def main(argv: list[str]) -> int:
    """Entry point."""
    match argv:
        case []:
            return cmd_verify(full=True)
        case ["branch"]:
            return cmd_verify(full=False)
        case ["areas"]:
            for area in load_areas():
                print(f"{area.name} [{area.hardware}]: {area.live}")
            return 0
        case ["areas", "--markdown"]:
            print(areas_markdown(), end="")
            return 0
        case ["commit-msg", path]:
            return cmd_commit_msg(path)
        case ["pre-push", remote, *rest]:
            return cmd_pre_push(remote, sys.stdin, rest[0] if rest else "")
        case ["install-hooks"]:
            return cmd_install_hooks()
        case ["pr"]:
            return cmd_pr()
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
