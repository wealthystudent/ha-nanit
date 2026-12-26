#!/usr/bin/env python3
"""Interactive release CLI for ha-nanit.

Single entry point for the release lifecycle:
  create PR → label → merge → weekly beta (auto-beta.yaml) → release stable

Stable releases are owner only: the tag ruleset restricts stable tags, and the
release-stable and pypi environments need the owner's approval. This CLI gives
both approvals for you. See docs/RELEASING.md for what GitHub Write access can
still do to releases directly.

Usage: python tools/release-cli.py
       just release
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import sys
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

import release_notes  # tools/, next to this script
import verify

try:
    from rich import box
    from rich.console import Console
    from rich.markup import escape
    from rich.panel import Panel
    from rich.prompt import Confirm, Prompt
    from rich.table import Table
except ImportError:
    print("\033[31mError: 'rich' required. Run: pip install rich\033[0m")
    sys.exit(1)

console = Console()

# ─── Config (repo-specific) ──────────────────────────────────────────

REPO_NAME = "ha-nanit"
RELEASE_WORKFLOW = "release.yaml"
RELEASE_RUN_NAME = "Release {tag}"  # run-name in release.yaml
STABLE_ENVIRONMENT = "release-stable"
PUBLISH_ENVIRONMENT = "pypi"  # every stable waits here for the owner
BETA_ENVIRONMENT = "pypi-beta"  # every beta waits here for either maintainer
SOAK_DAYS = 5  # how long a beta is out before it is offered as a stable
GATE_WAIT_SECONDS = 15 * 60  # the pypi gate opens after the CI gate and build
MAIN_BRANCH = "main"

# ─── Data model ──────────────────────────────────────────────────────

BETA_RE = re.compile(r"^v(\d+\.\d+\.\d+)-beta\.(\d+)$")
STABLE_RE = re.compile(r"^v(\d+\.\d+\.\d+)$")


def _is_newer(beta: BetaInfo, than: BetaInfo) -> bool:
    return (_vkey(beta.version), beta.beta_num) > (_vkey(than.version), than.beta_num)


def _vkey(version: str) -> list[int]:
    """Sort key for an X.Y.Z version string."""
    return [int(p) for p in version.split(".")]


@dataclass
class BetaInfo:
    tag: str  # v1.4.0-beta.1
    version: str  # 1.4.0
    beta_num: int  # 1
    date: str  # 2026-05-10
    released: bool  # has GitHub pre-release
    unverified: str = ""  # why a published beta can't be promoted, empty when it can

    @property
    def age(self) -> int:
        """Whole days since it was published."""
        try:
            return (datetime.now(UTC).date() - date.fromisoformat(self.date)).days
        except ValueError:
            return 0


@dataclass
class StableInfo:
    tag: str  # v1.4.0
    date: str  # 2026-05-10
    latest: bool  # is the latest stable


@dataclass
class State:
    branch: str = ""
    ahead: int = 0
    on_main: bool = False
    latest_stable: StableInfo | None = None
    stables: list[StableInfo] = field(default_factory=list)
    betas: list[BetaInfo] = field(default_factory=list)
    pr: dict[str, Any] | None = None
    repo: str = ""
    is_admin: bool = False

    @property
    def unreleased_betas(self) -> list[BetaInfo]:
        return [b for b in self.betas if not b.released]

    @property
    def released_betas(self) -> list[BetaInfo]:
        return [b for b in self.betas if b.released]

    @property
    def candidates(self) -> list[BetaInfo]:
        """What the owner can release: each version's soaked beta, then its newest."""
        offered: list[BetaInfo] = []
        for version, beta in sorted(
            self.promotable_versions.items(), key=lambda x: _vkey(x[0]), reverse=True
        ):
            offered.append(beta)
            newest = max(
                (b for b in self.released_betas if b.version == version and not b.unverified),
                key=lambda b: b.beta_num,
            )
            if newest is not beta:
                offered.append(newest)
        return offered

    @property
    def promotable_versions(self) -> dict[str, BetaInfo]:
        """The beta to promote for each version: the newest that has soaked.

        A newer beta never takes an older one that is ready off the menu, or a
        steady stream of betas would mean no stable ever. Only when none has
        soaked is the newest one offered, and the menu says how old it is.
        """
        stable_versions = {s.tag.lstrip("v") for s in self.stables}
        floor = _vkey(self.latest_stable.tag.lstrip("v")) if self.latest_stable else [0, 0, 0]
        versions: dict[str, BetaInfo] = {}
        for beta in self.betas:
            # Only versions ahead of the latest stable: older beta trains
            # were abandoned or superseded.
            if _vkey(beta.version) <= floor:
                continue
            # Only betas the pipeline actually published (a GitHub
            # pre-release exists). A bare tag was never gated or tested,
            # and promoting it could burn the stable version on a failure.
            if not beta.released or beta.unverified:
                continue
            if beta.version in stable_versions:
                continue
            best = versions.get(beta.version)
            rank = (beta.age >= SOAK_DAYS, beta.beta_num)
            if best is None or rank > (best.age >= SOAK_DAYS, best.beta_num):
                versions[beta.version] = beta
        return versions

    @property
    def pr_release_label(self) -> str | None:
        if not self.pr:
            return None
        for label in self.pr.get("labels", []):
            if label.startswith("release:"):
                return label
        return None

    @property
    def pr_has_release_label(self) -> bool:
        return self.pr_release_label is not None


# ─── Shell helpers ───────────────────────────────────────────────────


# Commands run without a shell: arguments such as PR titles and commit
# subjects come from contributors and must never be parsed by a shell.


async def sh(*args: str) -> str:
    """Run a command, return stdout or empty string on failure."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    return stdout.decode().strip() if proc.returncode == 0 else ""


async def sh_ok(*args: str) -> bool:
    """Run a command, return True if exit code 0."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await proc.communicate()
    return proc.returncode == 0


async def sh_result(*args: str) -> tuple[bool, str]:
    """Run a command, returning (succeeded, stripped stdout)."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    return proc.returncode == 0, stdout.decode().strip()


# ─── State fetching ──────────────────────────────────────────────────


async def fetch_state() -> State:
    """Fetch all release state in one parallel batch."""
    state = State()

    # Fetch first: the ahead count and tag list below read these refs.
    branch, _ = await asyncio.gather(
        sh("git", "branch", "--show-current"),
        sh("git", "fetch", "origin", "--tags", "--quiet"),
    )

    # All remaining network + git calls fire in parallel
    ahead, tags_raw, releases_json, runs_json, pr_json, repo_json = await asyncio.gather(
        sh("git", "rev-list", "--count", f"origin/{MAIN_BRANCH}..HEAD"),
        sh(
            "git",
            "for-each-ref",
            "--sort=version:refname",
            "--format=%(refname:short) %(creatordate:short)",
            "refs/tags/v*",
        ),
        sh("gh", "api", "repos/{owner}/{repo}/releases?per_page=100"),
        sh(
            "gh",
            "api",
            f"repos/{{owner}}/{{repo}}/actions/workflows/{RELEASE_WORKFLOW}/runs?branch={MAIN_BRANCH}&event=workflow_dispatch&per_page=100",
        ),
        sh(
            "gh",
            "pr",
            "list",
            "--state",
            "open",
            "--head",
            branch,
            "--json",
            "number,labels,title,url",
            "--limit",
            "1",
        )
        if branch
        else sh("true"),
        sh("gh", "repo", "view", "--json", "nameWithOwner,viewerPermission"),
    )

    state.branch = branch or "detached"
    if repo_json:
        repo_info = json.loads(repo_json)
        state.repo = repo_info["nameWithOwner"]
        state.is_admin = repo_info.get("viewerPermission") == "ADMIN"
    state.ahead = int(ahead) if ahead.isdigit() else 0
    state.on_main = state.branch == MAIN_BRANCH

    # Parse tag dates from git
    tag_dates: dict[str, str] = {}
    for line in (tags_raw or "").split("\n"):
        line = line.strip()
        if not line:
            continue
        parts = line.split(" ", 1)
        if len(parts) == 2:
            tag_dates[parts[0]] = parts[1]

    # Parse releases and release.yaml runs from GitHub
    released_tags: set[str] = set()
    unverified: dict[str, str] = {}
    release_dates: dict[str, str] = {}
    releases = json.loads(releases_json) if releases_json else []
    ok_titles, runs_bounded, oldest_run = _parse_successful_release_runs(runs_json)

    for r in releases:
        tag = r["tag_name"]
        is_pre = r.get("prerelease", False)
        is_draft = r.get("draft", False)
        date = (r.get("published_at") or "")[:10]
        if not is_draft:
            released_tags.add(tag)
            release_dates[tag] = date
        if not is_draft and is_pre:
            verified, reason = _check_official_beta_release(
                r, ok_titles, runs_bounded=runs_bounded, oldest_run_at=oldest_run
            )
            if not verified:
                unverified[tag] = reason

        if not is_pre and not is_draft and STABLE_RE.match(tag):
            info = StableInfo(
                tag=tag,
                date=date,
                latest=state.latest_stable is None,
            )
            state.stables.append(info)
            if state.latest_stable is None:
                state.latest_stable = info

    # Parse beta tags from git
    stable_versions = {s.tag.lstrip("v") for s in state.stables}
    for tag, date in tag_dates.items():
        m = BETA_RE.match(tag)
        if m:
            version = m.group(1)
            if version in stable_versions:
                continue
            state.betas.append(
                BetaInfo(
                    tag=tag,
                    version=version,
                    beta_num=int(m.group(2)),
                    date=release_dates.get(tag, date),
                    released=tag in released_tags,
                    unverified=unverified.get(tag, ""),
                )
            )

    # Sort betas by version descending
    state.betas.sort(
        key=lambda b: ([int(p) for p in b.version.split(".")], b.beta_num),
        reverse=True,
    )

    # Parse PR
    if pr_json:
        try:
            prs = json.loads(pr_json)
            if isinstance(prs, list) and prs:
                pr = prs[0]
                state.pr = {
                    "number": pr["number"],
                    "title": pr["title"],
                    "url": pr["url"],
                    "labels": [lbl["name"] for lbl in pr.get("labels", [])],
                }
        except (json.JSONDecodeError, KeyError):
            pass

    return state


# ─── Dashboard ───────────────────────────────────────────────────────


def render_dashboard(state: State) -> Panel:
    """Render the status dashboard panel."""
    lines: list[str] = []

    # Latest stable
    if state.latest_stable:
        lines.append(
            f"  [bold green]stable [/] "
            f"[bold]{state.latest_stable.tag}[/]  "
            f"[dim]({state.latest_stable.date})[/]"
        )
    else:
        lines.append("  [bold green]stable [/] [dim]none[/]")

    # Active betas
    released = state.released_betas
    if released:
        tags = "  ".join(f"[yellow]{b.tag}[/]" for b in released[:3])
        extra = f"  [dim]+{len(released) - 3} more[/]" if len(released) > 3 else ""
        lines.append(f"  [bold yellow]betas  [/] {tags}{extra}")

    unreleased = state.unreleased_betas
    if unreleased:
        tags = "  ".join(f"[cyan]{b.tag}[/]" for b in unreleased[:3])
        extra = f"  [dim]+{len(unreleased) - 3} more[/]" if len(unreleased) > 3 else ""
        lines.append(
            f"  [bold cyan]unpub. [/] {tags}{extra}  [dim](publishing or failed: retry)[/]"
        )

    lines.append("")

    # Current branch
    if not state.on_main:
        ahead_str = f"  [dim]({state.ahead} ahead of {MAIN_BRANCH})[/]" if state.ahead else ""
        lines.append(f"  [bold blue]branch [/] {state.branch}{ahead_str}")
    else:
        lines.append(f"  [bold blue]branch [/] {state.branch}")

    # PR status
    if state.pr:
        label_str = ""
        release_label = state.pr_release_label
        if release_label:
            label_str = f"  [green]({release_label})[/]"
        lines.append(
            f"  [bold magenta]pr     [/] "
            f"[bold]#{state.pr['number']}[/] {state.pr['title']}{label_str}"
        )

    content = "\n".join(lines)
    return Panel(
        content,
        title=f"[bold]{REPO_NAME}[/]",
        border_style="bright_blue",
        padding=(1, 2),
    )


# ─── Menu ────────────────────────────────────────────────────────────


@dataclass
class MenuItem:
    key: str
    label: str
    description: str
    action: str


def _version_bump(version: str, bump: str) -> str:
    """Compute bumped version string."""
    parts = [int(p) for p in version.split(".")]
    if bump == "patch":
        parts[2] += 1
    elif bump == "minor":
        parts[1] += 1
        parts[2] = 0
    elif bump == "major":
        parts[0] += 1
        parts[1] = 0
        parts[2] = 0
    return ".".join(str(p) for p in parts)


def build_menu(state: State) -> list[MenuItem]:
    """Build context-aware menu items."""
    items: list[MenuItem] = []

    if not state.on_main and not state.pr and state.ahead > 0:
        items.append(MenuItem("p", "Create PR", "push & open PR with release label", "create_pr"))

    if state.pr and not state.pr_has_release_label:
        items.append(MenuItem("t", "Tag PR", "add release label to current PR", "tag_pr"))

    if state.pr:
        items.append(
            MenuItem("m", "Merge PR", "squash-merge → ships with the next beta", "merge_pr")
        )

    if state.promotable_versions and state.is_admin:
        items.append(MenuItem("s", "Release stable", "ship to production", "release_stable"))

    if state.is_admin:
        items.append(
            MenuItem("a", "Approve release", "publish a beta or stable that waits", "approve")
        )

    items.append(MenuItem("v", "View releases", "release history & status", "view_releases"))
    items.append(MenuItem("r", "Retry pipeline", "re-trigger failed release workflow", "retry"))

    return items


def show_menu(items: list[MenuItem]) -> str:
    """Display menu and return selected action name."""
    console.print()
    for item in items:
        console.print(
            f"  [bold cyan]{item.key}[/])  [bold]{item.label:<16}[/][dim]{item.description}[/]"
        )
    console.print("  [dim]q)  Quit[/]")
    console.print()

    valid = {item.key: item.action for item in items}
    valid["q"] = "quit"

    while True:
        choice = console.input("  [bold]▸ [/]").strip().lower()
        if choice in valid:
            return valid[choice]
        console.print("  [red]Invalid choice.[/]")


# ─── Actions ─────────────────────────────────────────────────────────


def _ask_bump(state: State) -> str | None:
    """Ask for release bump type. Returns label or None."""
    current = state.latest_stable.tag.lstrip("v") if state.latest_stable else "0.0.0"

    console.print("\n  [bold]Include in a release?[/]")
    console.print(
        f"    [cyan]1)[/]  patch  [dim]({current} → {_version_bump(current, 'patch')})[/]"
    )
    console.print(
        f"    [cyan]2)[/]  minor  [dim]({current} → {_version_bump(current, 'minor')})[/]"
    )
    console.print(
        f"    [cyan]3)[/]  major  [dim]({current} → {_version_bump(current, 'major')})[/]"
    )
    console.print("    [dim]4)[/]  no release")

    label_map = {"1": "release:patch", "2": "release:minor", "3": "release:major"}
    choice = Prompt.ask("\n  [bold]Select[/]", choices=["1", "2", "3", "4"])
    return label_map.get(choice)


async def action_create_pr(state: State) -> None:
    """Create a PR for the current branch."""
    console.print()

    last_commit = await sh("git", "log", "-1", "--format=%s")
    title = Prompt.ask("  [bold]PR title[/]", default=last_commit)

    if not release_notes.TITLE_RE.match(title):
        console.print("  [red]✗ The title must be a conventional commit, e.g. 'fix: ...'.[/]")
        return

    label = _ask_bump(state)

    console.print(
        "\n  [bold]Changelog[/] [dim](what users will notice; becomes the release notes. "
        "Leave empty for 'none')[/]"
    )
    changelog = Prompt.ask("  [bold]▸[/]", default="none", show_default=False)
    if label and changelog.strip().lower() in ("", "none"):
        console.print("  [red]✗ A release label needs a changelog entry.[/]")
        return
    with console.status("  [bold]Running just verify..."):
        proc = await asyncio.create_subprocess_exec(
            "uv", "run", "tools/verify.py", stdout=asyncio.subprocess.PIPE
        )
        out = (await proc.communicate())[0].decode()
    receipt = re.search(r"^```text\nha-nanit verify .*?^```$", out, re.M | re.S)
    if proc.returncode != 0 or not receipt:
        console.print("  [red]✗ just verify failed. Run it, fix what it reports, try again.[/]")
        return
    needs = out.split("\nLive test: ", 1)[-1].split("\nTo fix:", 1)[0]
    console.print(f"\n  [bold]Live test[/] [dim]{needs.strip()}[/]")

    answers = {}
    for key, question in (
        ("what", "What does this do [dim](the change and why)[/]"),
        ("live", "Live test [dim](what you ran and saw, or 'not tested live' and why)[/]"),
        ("ai", "AI use [dim](none, or the tool and 'assisted' or 'generated and reviewed')[/]"),
    ):
        answers[key] = Prompt.ask(f"\n  [bold]{question}[/]\n  [bold]▸[/]").strip()
        if not answers[key]:
            console.print("  [red]✗ Every section needs an answer.[/]")
            return
    body = (
        f"## What does this do\n\n{answers['what']}\n\n"
        f"## Changelog\n\n{changelog.strip()}\n\n"
        f"## How I tested this\n\n**Live test:** {answers['live']}\n\n{receipt.group(0)}\n\n"
        f"## AI use\n\n{answers['ai']}\n"
    )

    head = await sh("git", "rev-parse", "HEAD")
    errors, _ = verify.pr_body_problems(title, body, [label] if label else [], "", [head])
    if errors:
        for error in errors:
            console.print(f"  [red]✗ {error}[/]")
        return

    with console.status("  [bold]Pushing branch..."):
        push_ok = await sh_ok("git", "push", "-u", "origin", state.branch)
    if not push_ok:
        console.print("  [red]✗ Failed to push branch.[/]")
        return
    console.print("  [green]✓[/] Branch pushed")

    label_args = ["--label", label] if label else []
    with console.status("  [bold]Creating PR..."):
        result = await sh(
            "gh",
            "pr",
            "create",
            "--title",
            title,
            "--body",
            body,
            "--base",
            MAIN_BRANCH,
            *label_args,
        )

    if result:
        console.print(f"  [green]✓[/] {result}")
    else:
        console.print("  [red]✗ Failed to create PR.[/]")


async def action_tag_pr(state: State) -> None:
    """Add a release label to an existing PR."""
    if not state.pr:
        return

    console.print(f"\n  PR [bold]#{state.pr['number']}[/]: {state.pr['title']}")

    label = _ask_bump(state)
    if not label:
        console.print("  [dim]No label selected.[/]")
        return

    with console.status("  [bold]Adding label..."):
        ok = await sh_ok("gh", "pr", "edit", str(state.pr["number"]), "--add-label", label)

    if ok:
        console.print(f"  [green]✓[/] Label [bold]{label}[/] added to PR #{state.pr['number']}")
    else:
        console.print("  [red]✗ Failed to add label.[/]")


async def action_merge_pr(state: State) -> None:
    """Squash-merge the current PR."""
    if not state.pr:
        return

    console.print(f"\n  Merging PR [bold]#{state.pr['number']}[/]: {state.pr['title']}")

    if state.pr_has_release_label:
        console.print(f"  Label: [green]{state.pr_release_label}[/] → ships with the next beta")
    else:
        console.print(
            "  [yellow]No release label: ships along, but is no reason for a beta by itself[/]"
        )

    if not Confirm.ask("\n  Squash-merge?"):
        return

    with console.status("  [bold]Merging..."):
        ok = await sh_ok(
            "gh", "pr", "merge", str(state.pr["number"]), "--squash", "--delete-branch"
        )

    if ok:
        console.print("  [green]✓[/] PR merged")
    else:
        console.print("  [red]✗ Failed to merge. Check CI status and approvals.[/]")


async def action_release_stable(state: State) -> None:
    """Promote a beta to stable release."""
    candidates = state.candidates
    floor = _vkey(state.latest_stable.tag.lstrip("v")) if state.latest_stable else [0, 0, 0]
    skipped = [b for b in state.released_betas if b.unverified and _vkey(b.version) > floor]
    for beta in skipped[:5]:
        console.print(f"  [dim]Not offered: {beta.tag}, {escape(beta.unverified)}[/]")
    if len(skipped) > 5:
        console.print(f"  [dim]... and {len(skipped) - 5} older betas, see View releases[/]")
    if not candidates:
        console.print("  [yellow]No versions to promote.[/]")
        return

    console.print("\n  [bold]Available versions:[/]")
    for i, beta in enumerate(candidates, 1):
        console.print(
            f"    [cyan]{i})[/]  [bold]v{beta.version}[/]  "
            f"[dim](from {beta.tag}, {beta.date}, {beta.age} days old)[/]"
        )

    choice = Prompt.ask(
        "\n  [bold]Release which version[/]",
        choices=[str(i) for i in range(1, len(candidates) + 1)],
    )
    beta = candidates[int(choice) - 1]
    ver = beta.version

    sha = await sh("git", "rev-list", "-n1", beta.tag)
    if not sha:
        console.print(f"  [red]Could not resolve commit for {beta.tag}[/]")
        return

    console.print(f"\n  [bold]{beta.tag} → v{ver}[/]")
    console.print(f"  Commit: [dim]{sha[:7]}[/]")
    if beta.age < SOAK_DAYS:
        console.print(f"  [yellow]Only {beta.age} days old. Betas normally get {SOAK_DAYS}.[/]")
    newer = [b.tag for b in state.released_betas if _is_newer(b, beta)]
    if newer:
        console.print(
            f"  [yellow]{newer[0]} is newer and stays out of this stable. Publish the next beta "
            "right after, so beta users don't get offered older code.[/]"
        )

    # Preflight the checks release.yaml would fail on, before the tag exists:
    # a stable tag can't be deleted or moved, so one refused after pushing is
    # stranded and burns the version. The workflow checks stay as backstop.
    if not await sh_ok("git", "cat-file", "-e", f"{sha}:uv.lock"):
        console.print("  [red]✗ That commit predates the uv pipeline and can't be released.[/]")
        return
    # A local tag can differ from the one that was published, and a pushed
    # stable tag can't be moved, so sign only the commit GitHub has.
    if await _remote_commit(beta.tag) != sha:
        console.print(f"  [red]✗ {beta.tag} here is not the commit it is on origin.[/]")
        return
    beta_ok, beta_reason = await _verify_official_beta(state, beta.tag)
    if not beta_ok:
        console.print(f"  [red]✗ Refusing to promote {beta.tag}: {escape(beta_reason)}[/]")
        return
    for environment in (STABLE_ENVIRONMENT, PUBLISH_ENVIRONMENT):
        if not await _has_reviewer(state, environment):
            console.print(
                f"  [red]✗ The {environment} environment has no required reviewer, "
                "so release.yaml would refuse this tag (see docs/RELEASING.md).[/]"
            )
            return

    if not Confirm.ask("\n  Confirm release?"):
        return

    with console.status("  [bold]Creating signed tag..."):
        tag_ok = await sh_ok("git", "tag", "-s", "-m", f"v{ver}", f"v{ver}", sha)
        push_ok = tag_ok and await sh_ok("git", "push", "origin", f"v{ver}")

    if not push_ok:
        console.print(
            "  [red]✗ Failed to create or push the tag (is your signing key available?).[/]"
        )
        return

    if not await _dispatch(f"v{ver}"):
        return
    await _approve_gates(state, f"v{ver}")


async def _remote_commit(tag: str) -> str:
    """The commit a tag points at on origin, or empty when it can't be read."""
    ref = f"refs/tags/{tag}"
    out = await sh("git", "ls-remote", "origin", ref, f"{ref}^{{}}")
    refs = {parts[1]: parts[0] for line in out.splitlines() if len(parts := line.split()) == 2}
    return refs.get(f"{ref}^{{}}") or refs.get(ref, "")


def _parse_successful_release_runs(runs_json: str) -> tuple[set[str] | None, bool, str]:
    """Parse release.yaml runs on main into (successful_titles, bounded_100, oldest_created_at)."""
    if not runs_json:
        return None, False, ""
    try:
        data = json.loads(runs_json)
    except json.JSONDecodeError:
        return None, False, ""
    runs = data.get("workflow_runs") if isinstance(data, dict) else None
    if not isinstance(runs, list):
        return None, False, ""
    bounded = len(runs) >= 100
    ts_vals = [
        str(r.get("created_at") or "") for r in runs if isinstance(r, dict) and r.get("created_at")
    ]
    oldest = min(ts_vals) if ts_vals else ""
    titles = {
        str(r["display_title"])
        for r in runs
        if isinstance(r, dict)
        and r.get("event") == "workflow_dispatch"
        and r.get("head_branch") == MAIN_BRANCH
        and r.get("status") == "completed"
        and r.get("conclusion") == "success"
        and r.get("display_title")
    }
    return titles, bounded, oldest


def _check_official_beta_release(
    rel: dict[str, Any],
    ok_titles: set[str] | None,
    *,
    runs_bounded: bool = False,
    oldest_run_at: str = "",
) -> tuple[bool, str]:
    """Validate that a GitHub release is an official workflow-published beta prerelease."""
    if not isinstance(rel, dict) or rel.get("draft") or not rel.get("prerelease"):
        return False, "release is not a published prerelease"
    tag = str(rel.get("tag_name") or "")
    author = (rel.get("author") or {}).get("login")
    if author != "github-actions[bot]":
        return False, f"release author is {author or 'unknown'}, expected github-actions[bot]"
    zips = [
        a for a in (rel.get("assets") or []) if isinstance(a, dict) and a.get("name") == "nanit.zip"
    ]
    if not zips or any(
        (z.get("uploader") or {}).get("login") != "github-actions[bot]" for z in zips
    ):
        return False, "nanit.zip missing or not uploaded by github-actions[bot]"
    if rel.get("immutable") is not True:
        return False, "beta release is not immutable"
    pub = str(rel.get("published_at") or "")
    if ok_titles is None:
        return False, "could not verify matching successful release.yaml run on main"
    within = (not runs_bounded) or (not oldest_run_at) or (not pub) or (pub >= oldest_run_at)
    if within and f"Release {tag}" not in ok_titles:
        return False, f"no matching successful {RELEASE_WORKFLOW} run on {MAIN_BRANCH}"
    return True, ""


async def _verify_official_beta(state: State, tag: str) -> tuple[bool, str]:
    """Verify a beta tag has an official published prerelease and successful release.yaml provenance."""
    raw, runs_json = await asyncio.gather(
        sh("gh", "api", f"repos/{state.repo}/releases/tags/{tag}"),
        sh(
            "gh",
            "api",
            f"repos/{state.repo}/actions/workflows/{RELEASE_WORKFLOW}/runs?branch={MAIN_BRANCH}&event=workflow_dispatch&per_page=100",
        ),
    )
    if not raw:
        return False, "no published GitHub release found for tag"
    try:
        rel = json.loads(raw)
    except json.JSONDecodeError:
        return False, "could not parse GitHub release metadata"
    ok_titles, bounded, oldest = _parse_successful_release_runs(runs_json)
    return _check_official_beta_release(rel, ok_titles, runs_bounded=bounded, oldest_run_at=oldest)


async def _has_reviewer(state: State, environment: str) -> bool:
    """Whether an environment has a required reviewer (release.yaml fails closed without)."""
    reviewers = await sh(
        "gh",
        "api",
        f"repos/{state.repo}/environments/{environment}",
        "--jq",
        '[.protection_rules[] | select(.type == "required_reviewers")] | length',
    )
    return reviewers.isdigit() and int(reviewers) >= 1


async def _dispatch(tag: str) -> bool:
    """Dispatch the release workflow for a tag."""
    with console.status("  [bold]Dispatching release workflow..."):
        ok = await sh_ok(
            "gh", "workflow", "run", RELEASE_WORKFLOW, "--ref", MAIN_BRANCH, "-f", f"tag_name={tag}"
        )
    if ok:
        console.print(f"  [green]✓[/] {RELEASE_WORKFLOW} dispatched for {tag}")
    else:
        console.print("  [red]✗ Failed to dispatch workflow.[/]")
    return ok


async def _release_runs() -> list[dict[str, Any]]:
    """Recent runs of the release workflow."""
    return list(
        json.loads(
            await sh(
                "gh",
                "run",
                "list",
                "--workflow",
                RELEASE_WORKFLOW,
                "--limit",
                "20",
                "--json",
                "databaseId,displayTitle,status,url,createdAt",
            )
            or "[]"
        )
    )


async def _pending(state: State, run_id: int) -> list[dict[str, Any]]:
    """The gates a run waits on, each with its environment."""
    return list(
        json.loads(
            await sh("gh", "api", f"repos/{state.repo}/actions/runs/{run_id}/pending_deployments")
            or "[]"
        )
    )


COMMIT_PREVIEW_LIMIT = 30


async def _show_contents(tag: str) -> bool:
    """What a release ships: its commits since the stable before it.

    False when it cannot show them for the tag on origin: nothing is approved then.
    """
    ref = f"refs/tags/{tag}"
    has_tag, local = await sh_result("git", "rev-parse", "--verify", "--quiet", ref)
    if not has_tag:
        fetched, _ = await sh_result("git", "fetch", "origin", "tag", tag, "--quiet")
        if fetched:
            has_tag, local = await sh_result("git", "rev-parse", "--verify", "--quiet", ref)
        if not has_tag:
            console.print(
                f"  [red]✗ Could not fetch tag {tag} from origin; cannot list commits.[/]"
            )
            return False
    # The run builds what the tag points at on origin now, so list that or nothing.
    ok_remote, remote = await sh_result("git", "ls-remote", "origin", ref)
    remote_oid = next(
        (line.split()[0] for line in remote.splitlines() if line.split()[1:] == [ref]), ""
    )
    if not ok_remote or not remote_oid:
        console.print(f"  [red]✗ Could not read tag {tag} on origin; cannot list commits.[/]")
        return False
    if remote_oid != local:
        console.print(
            f"  [red]✗ Tag {tag} here is not the one on origin, which the run builds. "
            f"Check why it moved before approving.[/]"
        )
        return False
    # The newest stable among the tag's ancestors, as release_notes.py finds it.
    ok_prev, previous = await sh_result(
        "git",
        "describe",
        "--tags",
        "--abbrev=0",
        "--match",
        "v[0-9]*.[0-9]*.[0-9]*",
        "--exclude",
        "*-*",
        f"{local}^",
    )
    if not ok_prev or not STABLE_RE.match(previous):
        previous = ""
    span = f"{previous}..{local}" if previous else local
    ok_log, log = await sh_result(
        "git", "log", "--oneline", "--no-decorate", "-n", str(COMMIT_PREVIEW_LIMIT + 1), span
    )
    if not ok_log:
        console.print(f"  [red]✗ Could not list commits for {span}.[/]")
        return False
    lines = log.splitlines()
    truncated = len(lines) > COMMIT_PREVIEW_LIMIT
    shown = lines[:COMMIT_PREVIEW_LIMIT]
    console.print(f"  [bold]{tag}[/] contains, since {previous or 'the start'}:")
    for line in shown or ["(nothing new)"]:
        console.print(f"    [dim]{escape(line)}[/]")
    if truncated:
        console.print(f"    [dim]… truncated to {COMMIT_PREVIEW_LIMIT} commits[/]")
    return True


async def _approve(
    state: State, run: dict[str, Any], tag: str, gates: list[dict[str, Any]]
) -> bool:
    """Ask, then approve the given gates of a run. False when left pending."""
    names = ", ".join(sorted(g["environment"]["name"] for g in gates))
    console.print(f"  Run: [dim]{run['url']}[/]")
    if not Confirm.ask(f"  Approve [bold]{names}[/] for [bold]{tag}[/]?"):
        console.print("  [yellow]Left pending. Approve or reject it from the Actions tab.[/]")
        return False
    args = [
        "gh",
        "api",
        "-X",
        "POST",
        f"repos/{state.repo}/actions/runs/{run['databaseId']}/pending_deployments",
    ]
    for gate in gates:
        args += ["-F", f"environment_ids[]={gate['environment']['id']}"]
    args += ["-f", "state=approved", "-f", "comment=Approved from just release"]
    if await sh_ok(*args):
        console.print(f"  [green]✓[/] Approved {names}")
        return True
    console.print("  [red]✗ Approval failed. Approve it from the Actions tab.[/]")
    return False


async def _approve_gates(state: State, tag: str, wanted: set[str] | None = None) -> None:
    """Approve each gate of the run just dispatched for tag, as it opens.

    A stable waits at release-stable before its CI gate, then at pypi after the
    build, so the second gate opens minutes after the first. A beta waits once,
    at pypi-beta after the build.
    """
    title = RELEASE_RUN_NAME.format(tag=tag)
    if wanted is None:
        stable = STABLE_RE.match(tag)
        wanted = {PUBLISH_ENVIRONMENT, STABLE_ENVIRONMENT} if stable else {BETA_ENVIRONMENT}
        if not await _show_contents(tag):
            console.print(f"  [yellow]{tag} left pending. Approve it from the Actions tab.[/]")
            return
    while wanted:
        found: tuple[dict[str, Any], list[dict[str, Any]]] | None = None
        with console.status(f"  [bold]Waiting for the {' and '.join(sorted(wanted))} gate..."):
            for _ in range(GATE_WAIT_SECONDS // 5):
                await asyncio.sleep(5)
                run = next(
                    (
                        r
                        for r in await _release_runs()
                        if r["displayTitle"] == title and r["status"] != "completed"
                    ),
                    None,
                )
                if not run:
                    continue
                gates = [
                    g
                    for g in await _pending(state, run["databaseId"])
                    if g["environment"]["name"] in wanted
                ]
                if gates:
                    found = (run, gates)
                    break
        if not found:
            console.print("  [yellow]Gate not reached yet. Approve it from the Actions tab.[/]")
            return
        run, gates = found
        if not await _approve(state, run, tag, gates):
            return
        wanted -= {g["environment"]["name"] for g in gates}
    console.print(f"  [green]✓[/] {tag} publishes to PyPI, then the GitHub release HACS uses")


async def action_approve(state: State) -> None:
    """Approve a beta or stable that waits at a gate."""
    with console.status("  [bold]Looking for waiting releases..."):
        runs = [r for r in await _release_runs() if r["status"] == "waiting"]
        waiting = [(r, await _pending(state, r["databaseId"])) for r in runs]
    waiting = [(r, g) for r, g in waiting if g]
    if not waiting:
        console.print("  [dim]No release is waiting for approval.[/]")
        return

    console.print("\n  [bold]Waiting for approval:[/]")
    for i, (run, gates) in enumerate(waiting, 1):
        names = ", ".join(sorted(g["environment"]["name"] for g in gates))
        console.print(f"    [cyan]{i})[/]  {run['displayTitle']}  [dim]({names})[/]")
    choice = Prompt.ask(
        "\n  [bold]Approve which[/]", choices=[str(i) for i in range(1, len(waiting) + 1)]
    )
    run, gates = waiting[int(choice) - 1]
    tag = run["displayTitle"].removeprefix("Release ").strip()
    if not await _show_contents(tag):
        console.print(f"  [yellow]{tag} left pending. Approve it from the Actions tab.[/]")
        return
    if await _approve(state, run, tag, gates) and STABLE_RE.match(tag):
        names = {g["environment"]["name"] for g in gates}
        if PUBLISH_ENVIRONMENT not in names:
            await _approve_gates(state, tag, {PUBLISH_ENVIRONMENT})


async def action_view_releases(state: State) -> None:
    """Show release history."""
    table = Table(
        box=box.ROUNDED,
        border_style="bright_blue",
        title="releases",
        title_style="bold",
    )
    table.add_column("Version", style="bold")
    table.add_column("Type")
    table.add_column("Status")
    table.add_column("Date", style="dim")

    for s in state.stables[:10]:
        status = "[bold green]latest[/]" if s.latest else "previous"
        table.add_row(s.tag, "[green]stable[/]", status, s.date)

    for b in state.released_betas:
        status = f"released [dim]({escape(b.unverified)})[/]" if b.unverified else "released"
        table.add_row(b.tag, "[yellow]beta[/]", f"[yellow]{status}[/]", b.date)

    for b in state.unreleased_betas:
        table.add_row(b.tag, "[cyan]tag[/]", "[dim]unpublished[/]", b.date)

    if not state.stables and not state.betas:
        console.print("\n  [dim]No releases yet.[/]")
    else:
        console.print()
        console.print(table)


async def action_retry(state: State) -> None:
    """Re-trigger the release workflow for a tag."""
    candidates = [
        t
        for t in (
            await sh(
                "git", "tag", "--list", "v*", "--sort=-creatordate", "--format=%(refname:short)"
            )
        ).splitlines()
        if BETA_RE.match(t) or STABLE_RE.match(t)
    ][:20]
    # release.yaml runs main's CI against the tag's tree, which only works for
    # trees that have uv.lock. Older tags can't be rebuilt; don't offer them.
    rebuildable = await asyncio.gather(
        *(sh_ok("git", "cat-file", "-e", f"{t}:uv.lock") for t in candidates)
    )
    tags = [t for t, ok in zip(candidates, rebuildable, strict=True) if ok][:10]

    if not tags:
        console.print("  [yellow]No release tags built on the current pipeline.[/]")
        return

    console.print("\n  [bold]Recent release tags:[/]")
    for i, tag in enumerate(tags, 1):
        console.print(f"    [cyan]{i})[/]  {tag}")

    choice = Prompt.ask(
        "\n  [bold]Retry which tag[/]",
        choices=[str(i) for i in range(1, len(tags) + 1)],
    )
    tag = tags[int(choice) - 1]

    if not Confirm.ask(f"  Re-run {RELEASE_WORKFLOW} for [bold]{tag}[/]?"):
        return

    if await _dispatch(tag) and state.is_admin:
        await _approve_gates(state, tag)


# ─── Main loop ───────────────────────────────────────────────────────

ACTIONS: dict[str, Any] = {
    "create_pr": action_create_pr,
    "tag_pr": action_tag_pr,
    "merge_pr": action_merge_pr,
    "release_stable": action_release_stable,
    "approve": action_approve,
    "view_releases": action_view_releases,
    "retry": action_retry,
}


async def main_loop() -> None:
    """Main interactive loop."""
    with console.status("  [bold]Loading...", spinner="dots"):
        state = await fetch_state()

    while True:
        console.clear()
        console.print(render_dashboard(state))

        items = build_menu(state)
        action = show_menu(items)

        if action == "quit":
            break

        handler = ACTIONS.get(action)
        if handler:
            await handler(state)

        console.print()
        console.input("  [dim]Press Enter to continue[/]")

        with console.status("  [bold]Refreshing...", spinner="dots"):
            state = await fetch_state()


def main() -> None:
    """Entry point."""
    for cmd in ("git", "gh"):
        if not shutil.which(cmd):
            console.print(f"[red]Error: '{cmd}' not found in PATH.[/]")
            sys.exit(1)

    try:
        asyncio.run(main_loop())
    except KeyboardInterrupt:
        console.print("\n[dim]Bye.[/]")


if __name__ == "__main__":
    main()
