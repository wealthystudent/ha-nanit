# Security policy

## Reporting a vulnerability

Report it privately through GitHub: the repository's **Security** tab →
**Report a vulnerability**
(<https://github.com/wealthystudent/ha-nanit/security/advisories/new>). Please
don't open a public issue, pull request or discussion for it.

Say what you found, how to reproduce it and which version it affects. The
maintainers answer there, agree a fix and a disclosure date with you, and
credit you in the advisory unless you'd rather not be named.

## Supported versions

The latest stable release and the current beta get security fixes.

## How a release is protected

- Every change reaches `main` through a pull request that someone who didn't
  write it reviewed, as if it could be malicious. A maintainer approves every
  contribution from outside, a maintainer's own may be approved by the
  [review agent](docs/VERIFYING.md#the-review-agent)
  ([checklist section 25](docs/SECURITY_AUDIT_CHECKLIST.md#25-malicious-contribution-review)).
  Changes to CI, release tooling and dependencies need a maintainer who didn't
  write them, changes to the agent rules the owner.
- Commits on `main` and stable release tags are signed, and tags can't be
  moved or deleted. Beta tags (`vX.Y.Z-beta.N`) are lightweight refs pointing
  to signed commits on `main` rather than annotated signed tags.
- A stable release waits for the owner's approval at the `release-stable` and
  `pypi` environments. A beta gets a security review and waits for either
  maintainer's approval at `pypi-beta`. `aionanit` goes to PyPI through trusted
  publishing (no stored token), and `release.yaml` publishes the integration zip
  HACS installs to an immutable GitHub release. GitHub `Write` collaborators still have API
  permission to create GitHub releases directly on existing unreleased tags or
  unprotected non-`v*` tags, and to edit assets on older mutable releases.

`v1.14.2` and every release from `v1.15.0-beta.21` onward are immutable. To
verify a release's integrity and immutability on GitHub (note this proves
GitHub release integrity and immutability rather than which workflow built it):

```bash
gh release verify v1.14.2 --repo wealthystudent/ha-nanit
gh release verify-asset v1.14.2 nanit.zip --repo wealthystudent/ha-nanit
```

PyPI shows the same provenance for `aionanit` under each file's
"Provenance" section.
