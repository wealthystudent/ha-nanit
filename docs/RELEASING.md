# Releasing

The git tag is the only source of truth for versions. Version files on `main`
hold a `0.0.0` placeholder, and the release workflow writes the real version
into the build. Nothing is committed to `main` at release time.

## Flow

```
PR with release:patch|minor|major label
  │  merge (squash)
  ▼
auto-beta.yaml ── tags the merge commit vX.Y.Z-beta.N ── dispatches ──┐
                                                                     ▼
release.yaml:  resolve → CI gate → build → approve (pypi) → PyPI → GitHub pre-release + nanit.zip
                                                                                        │
HACS beta users get it ◄────────────────────────────────────────────────────────────────┘

owner: just release → Release stable
  │  signed tag vX.Y.Z on the beta's commit, dispatch, approve both gates
  ▼
release.yaml:  resolve → approve (release-stable) → CI gate → build → approve (pypi) → PyPI → GitHub release
```

- **Betas are built automatically, published by the owner.** Merging a PR
  with a `release:*` label creates a lightweight tag on the signed merge commit
  and builds a beta, which waits at the `pypi` gate until the owner approves it
  (`just release` → Approve release, which lists the commits it ships). Official
  workflow publishes to PyPI and HACS wait on that approval (see the GitHub
  `Write` collaborator caveat below). PRs without a label (docs, tests, chores)
  ship with the next labelled merge or stable.
- **One beta train.** The next version is the latest stable bumped by the
  largest label among all PRs merged since it, and never lower than a beta
  already in flight: a patch merged while `v1.13.0-beta.2` exists becomes
  `v1.13.0-beta.3`. Because `auto-beta.yaml` inspects every unshipped PR since
  the latest version tag and computes the bump from every PR since the stable,
  a run superseded by a burst of merges loses nothing; the next run cuts a beta
  containing those PRs and honours their labels.
- **Stable is a promotion.** It tags the exact commit of a published beta, so
  what ships is what was tested. `just release` only offers betas that have a
  GitHub pre-release; a bare beta tag was never gated.
- **Nothing half-published.** The GitHub release is created last, after PyPI.
  HACS never sees a release whose zip or `aionanit` version is missing.

## Who can do what

| Action | Who | Enforced by |
|--------|-----|-------------|
| Merge PRs, start betas (via labels), retry pipelines | Collaborators, once a code owner who didn't write the PR approves it | Write access, branch ruleset, `.github/CODEOWNERS` |
| Publish official releases (beta or stable) via `release.yaml` to PyPI and HACS | Owner | `pypi` environment, owner is the required reviewer |
| Approve changes to CI, tooling, dependencies and agent rules | Owner | `.github/CODEOWNERS` |
| Create stable tags `vX.Y.Z` (annotated, signed) | Owner | Tag ruleset (beta tags are excluded; `auto-beta.yaml` creates lightweight beta tags on signed commits) |
| Publish a stable release via `release.yaml` to PyPI and HACS | Owner | `release-stable` environment, owner is the required reviewer |
| Publish to PyPI at all | Only `release.yaml` on `main` | PyPI trusted publishing + `pypi` environment limited to `main` |

Note on GitHub Releases API permissions: the `pypi` environment gates PyPI and
official workflow-published HACS releases, not direct GitHub API calls. Because
collaborators hold `Write` access, GitHub still permits `Write` collaborators
to publish a GitHub Release directly on an existing unreleased tag (such as
`v1.15.0-beta.20` and other historical bare tags) or an unprotected non-`v*`
tag, and to edit assets on the 133 legacy mutable releases (`<= v1.14.1`,
before immutability was enabled). Immutable releases apply from
`v1.15.0-beta.21` and `v1.14.2` onward; `gh release verify` proves release
integrity and immutability on GitHub rather than which workflow built it.

The release workflow also refuses:

- tags that are not `vX.Y.Z` or `vX.Y.Z-beta.N`,
- tags that don't point into `main`'s history,
- tags whose tree has no `uv.lock` (built before this pipeline, see Retrying),
- stable tags while `release-stable` has no required reviewer, and any tag
  while `pypi` has none. GitHub creates a missing environment with no
  protection, so the workflow fails closed instead of trusting it,
- refreshing notes on an existing GitHub release that was not authored by
  `github-actions[bot]`, whose `nanit.zip` was not uploaded by
  `github-actions[bot]`, or that is published with `immutable != true` (a
  tripwire against polishing an out-of-band release).

## Release notes

Every PR describes its user-facing change under `## Changelog` in its
description (the PR template has the section). The `PR Metadata` check
enforces it:

- `feat`/`fix`/`perf` PRs need user-facing text or a literal `none`. The
  untouched template (an empty section) fails.
- PRs with a release label need real text; `none` isn't enough for something
  that publishes a release.
- Other types may leave it empty.

`tools/release_notes.py` assembles notes from every PR merged since the
previous stable release, grouped into Breaking changes, Added, Fixed and
Changed, and credits the authors. Betas therefore show everything the next
stable will contain. Preview what `main` would ship with `just notes`.

To fix notes after release, edit the PR's Changelog section and re-run the
pipeline for that tag (`just release` → Retry). The rerun is idempotent: PyPI
skips existing files and the notes are replaced. The zip of a published
release never changes: releases are immutable, so a broken one is fixed with
a new version.

`CHANGELOG.md` holds the history up to 1.12.2.

## Commands

```bash
just notes      # preview release notes for what main would ship now
just release    # create PR, label, merge, release stable (owner), retry
```

## Retrying a failed pipeline

Fix the workflow on `main` (via PR), then `just release` → Retry and pick the
tag. `release.yaml` always runs from `main`, so the fix applies while the build
still uses the original tag's code. The gate's Workflow Lint checks `main`'s
workflows for the same reason.

Because the gate is `main`'s `ci.yaml` run against the tag's tree, only tags
built on this pipeline (their tree has `uv.lock`) can be retried. Retry hides
older tags and the workflow refuses them.

## Repository settings (owner)

The guarantees above depend on these settings. Only admins can change them.

| Setting | Value | Why |
|---------|-------|-----|
| Merge methods | Squash only, title = PR title, body = PR body | Commits on `main` are GitHub-signed squashes. Release notes find PRs by the `(#N)` squash suffix. |
| Branch ruleset on `main` | Signed commits, PR required with 1 approval and code owner review, approval of the last push, stale approvals dismissed, required checks `CI OK` and `PR Metadata` (`Security Scan` runs on every PR); admin bypass only through a PR | Nothing reaches `main` that someone other than its author didn't review and CI didn't test, and neither maintainer merges alone. `PR Metadata` also names unverified commits, which the ruleset would block without saying why. |
| Tag ruleset "only wealthy" (exists) | All tags: no deletion, no update, no force push, signed; admin bypass | A published version can never be moved and rebuilt from different code. Beta tags created by `auto-beta.yaml` are lightweight refs to signed commits; stable tags are signed annotated tags. |
| Tag ruleset for stable tags | Restrict creation of `refs/tags/v*`, excluding `refs/tags/v*-beta.*`; admin bypass | Only the owner can cut a stable tag. Beta tags stay open for auto-beta. |
| Immutable releases | On (from `v1.15.0-beta.21` / `v1.14.2` onward) | A published release's zip and tag can't be swapped afterwards, by a person or a workflow token. Legacy releases `<= v1.14.1` remain mutable. |
| Environment `release-stable` | Required reviewer: owner | Owner approves every stable publish (`just release` does it for you). |
| Environment `pypi` | Deployment branches: `main` only; required reviewer: owner | Only `main`'s `release.yaml` can publish to PyPI and run the official GitHub Release job, and only once the owner approves. `release.yaml` fails closed without the reviewer. |
| Code scanning | CodeQL default setup, extended queries | Flags injection, unsafe deserialization and workflow problems on every PR and on `main`. |
| Actions | "Allow GitHub Actions to create and approve pull requests" off | No workflow can approve its own PR. |
| PyPI trusted publisher for `aionanit` | Workflow `release.yaml`, environment `pypi` | No long-lived PyPI token exists. |
| Collaborators | Write (a personal-account repo has no finer roles) | Merge reviewed PRs, label, start betas and retry. Settings, stable tags, PyPI publishing, official workflow releases and CODEOWNERS owner paths stay with the owner (note GitHub `Write` still permits direct Release API calls on existing unreleased tags, unprotected non-`v*` tags, and legacy mutable releases). |
