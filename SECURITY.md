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

- Every change reaches `main` through a pull request that a maintainer who
  didn't write it reviewed, as if it could be malicious
  ([checklist section 25](docs/SECURITY_AUDIT_CHECKLIST.md#25-malicious-contribution-review)).
  Changes to CI, release tooling, dependencies and agent rules need the owner.
- Commits on `main` and release tags are signed, and a tag can't be moved or
  deleted.
- Nothing is published until the owner approves it: `aionanit` goes to PyPI
  through trusted publishing (no stored token), and the integration zip HACS
  installs is attached to an immutable GitHub release.

To check that a release (from the first one after December 2026) is the one
this repository published:

```bash
gh release verify v1.2.3 --repo wealthystudent/ha-nanit
gh release verify-asset v1.2.3 nanit.zip --repo wealthystudent/ha-nanit
```

PyPI shows the same provenance for `aionanit` under each file's
"Provenance" section.
