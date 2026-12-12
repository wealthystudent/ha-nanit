"""Tests for tools/dep_audit.py."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
TOOL_PATH = ROOT / "tools" / "dep_audit.py"
_SPEC = importlib.util.spec_from_file_location("dep_audit", TOOL_PATH)
assert _SPEC and _SPEC.loader
dep_audit = importlib.util.module_from_spec(_SPEC)
sys.modules["dep_audit"] = dep_audit
_SPEC.loader.exec_module(dep_audit)

VALID_SHA256 = "sha256:" + "a" * 64
VALID_SHA256_2 = "sha256:" + "b" * 64
VALID_SRI = "sha512-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


def test_parse_uv_lock_preserves_multi_version_and_rejects_untrusted_local() -> None:
    lock = f"""
[[package]]
name = "aionanit"
version = "0.0.0"
source = {{ editable = "packages/aionanit" }}

[[package]]
name = "sneaky"
version = "1.0.0"
source = {{ directory = "vendor/sneaky" }}

[[package]]
name = "aiohttp"
version = "3.13.0"
source = {{ registry = "https://pypi.org/simple" }}
sdist = {{ url = "https://files.pythonhosted.org/packages/aiohttp-3.13.0.tar.gz", hash = "{VALID_SHA256}", upload-time = "2026-11-01T00:00:00Z" }}

[[package]]
name = "aiohttp"
version = "3.13.1"
source = {{ registry = "https://pypi.org/simple" }}
sdist = {{ url = "http://evil.example/aiohttp-3.13.1.tar.gz", hash = "md5:123" }}
"""
    pkgs = dep_audit.parse_uv_lock(lock, workspace_paths={".", "packages/aionanit"})
    assert len(pkgs) == 4
    aiohttp_versions = {p.version for p in pkgs.values() if p.name == "aiohttp"}
    assert aiohttp_versions == {"3.13.0", "3.13.1"}
    assert any(p.local for p in pkgs.values() if p.name == "aionanit")
    assert all(not p.local for p in pkgs.values() if p.name == "sneaky")

    findings = dep_audit.check_lockfile_integrity(pkgs, {}, None)
    rules = {f.rule for f in findings}
    assert "foreign package source" in rules
    assert "foreign artifact url" in rules
    assert "invalid package hash" in rules
    assert any("sneaky" in f.detail for f in findings)
    assert all(f.severity == dep_audit.BLOCK for f in findings)


def test_parse_npm_lock_format_identity_shrinkwrap_and_effective_npmrc() -> None:
    v1_pkgs, v1_findings = dep_audit.parse_npm_lock(json.dumps({"lockfileVersion": 1}))
    assert v1_pkgs == {}
    assert any(f.rule == "unsupported npm lockfile format" for f in v1_findings)

    lock = json.dumps(
        {
            "lockfileVersion": 3,
            "packages": {
                "": {"name": "nanit-card"},
                "node_modules/lit": {
                    "version": "3.2.0",
                    "resolved": "https://registry.npmjs.org/lit/-/lit-3.2.0.tgz",
                    "integrity": VALID_SRI,
                },
                "node_modules/@rollup/plugin-terser": {
                    "version": "1.0.0",
                    "resolved": "https://registry.npmjs.org/@rollup/plugin-terser/-/plugin-terser-1.0.0.tgz",
                    "integrity": VALID_SRI,
                },
                "node_modules/swapped": {
                    "version": "1.0.0",
                    "resolved": "https://registry.npmjs.org/evil/-/evil-1.0.0.tgz",
                    "integrity": VALID_SRI,
                },
                "node_modules/no-resolved": {
                    "version": "1.0.0",
                    "integrity": VALID_SRI,
                },
                "node_modules/linked": {
                    "link": True,
                    "resolved": "../outside",
                },
            },
        }
    )
    pkgs, parse_findings = dep_audit.parse_npm_lock(lock)
    assert any(f.rule == "unexpected npm link package" for f in parse_findings)

    # Later ignore-scripts=false must override earlier ignore-scripts=true, and
    # inline comments on ignore-scripts=true must be stripped cleanly.
    npmrc = "ignore-scripts=true # ok\n# comment\nignore-scripts=false ; override\n"
    findings = dep_audit.check_lockfile_integrity({}, pkgs, npmrc, has_npm_shrinkwrap=True)
    rules = {(f.severity, f.rule) for f in findings}
    assert (dep_audit.BLOCK, "unexpected npm-shrinkwrap.json") in rules
    assert (dep_audit.BLOCK, "foreign or mismatched npm tarball") in rules
    assert (dep_audit.BLOCK, "missing resolved url") in rules
    assert (dep_audit.REVIEW, "npm scripts allowed") in rules

    clean_pkgs = {k: pkgs[k] for k in ("node_modules/lit", "node_modules/@rollup/plugin-terser")}
    assert (
        dep_audit.check_lockfile_integrity({}, clean_pkgs, "ignore-scripts=true # inline comment\n")
        == []
    )


def test_yaml_workflow_parser_skips_run_blocks_checks_docker_and_strict_zizmor() -> None:
    zizmor_cfg = """
rules:
  some-other-rule:
    config:
      policies:
        evil/*: any
  unpinned-uses:
    config:
      policies:
        home-assistant/actions/*: any
        "*": hash-pin
"""
    allowlist = dep_audit.parse_zizmor_unpinned_allowlist(zizmor_cfg)
    assert allowlist == ["home-assistant/actions/*"]

    wf = """
jobs:
  build:
    container: { image: ghcr.io/example/build:latest }
    services:
      db: { image: postgres:16 }
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
      - uses: home-assistant/actions/hassfest@master
      - uses: evil/action@v1
      - uses: docker://alpine:latest
      - uses: ./local-actions/helper
      - name: Script containing decoy uses line
        run: |
          uses: decoy/not-an-action@v1
          image: decoy:latest
"""
    actions, images, local_actions = dep_audit.parse_workflow_refs(".github/workflows/ci.yaml", wf)
    assert local_actions == ["local-actions/helper"]
    assert not any("decoy" in a.raw for a in actions)
    assert not any("decoy" in i.image for i in images)

    action_findings = dep_audit.check_workflow_pins(actions, allowlist)
    assert len(action_findings) == 1
    assert "evil/action@v1" in action_findings[0].detail

    image_findings = dep_audit.check_docker_images(images)
    assert len(image_findings) == 3
    assert sum(1 for f in image_findings if f.severity == dep_audit.BLOCK) == 2
    assert sum(1 for f in image_findings if f.severity == dep_audit.REVIEW) == 1


def test_docker_compose_image_checks() -> None:
    compose = """
services:
  a:
    image: ghcr.io/home-assistant/home-assistant:stable
  b:
    image: ghcr.io/home-assistant/home-assistant:2026.10.4
  c:
    image: ghcr.io/home-assistant/home-assistant:2026.10.4@sha256:23f4dfbb69ce76315dbc4de7915504f1c2dcecd7ca2648113a493a385972e133
"""
    refs = dep_audit.parse_docker_compose_images("dev/docker-compose.yml", compose)
    findings = dep_audit.check_docker_images(refs)
    assert len(findings) == 2
    assert findings[0].severity == dep_audit.BLOCK
    assert findings[1].severity == dep_audit.REVIEW


def test_diff_packages_detects_tamper_new_wheel_and_same_version_install_script() -> None:
    art1 = dep_audit.Artifact(
        "https://files.pythonhosted.org/a-1.0.0.whl", VALID_SHA256, "a-1.0.0.whl"
    )
    art1_tampered = dep_audit.Artifact(
        "https://files.pythonhosted.org/a-1.0.0.whl", VALID_SHA256_2, "a-1.0.0.whl"
    )
    art2 = dep_audit.Artifact(
        "https://files.pythonhosted.org/b-1.0.0.whl", VALID_SHA256, "b-1.0.0.whl"
    )
    art2_extra = dep_audit.Artifact(
        "https://files.pythonhosted.org/b-1.0.0-arm64.whl", VALID_SHA256_2, "b-1.0.0-arm64.whl"
    )
    npm_art = dep_audit.Artifact(
        "https://registry.npmjs.org/c/-/c-1.0.0.tgz", VALID_SRI, "c-1.0.0.tgz"
    )

    base = {
        "a": dep_audit.Package(
            "a", "PyPI", "a", "1.0.0", "registry https://pypi.org/simple", (art1,)
        ),
        "b": dep_audit.Package(
            "b", "PyPI", "b", "1.0.0", "registry https://pypi.org/simple", (art2,)
        ),
        "c": dep_audit.Package(
            "c", "npm", "c", "1.0.0", "registry https://registry.npmjs.org/", (npm_art,)
        ),
    }
    head = {
        "a": dep_audit.Package(
            "a", "PyPI", "a", "1.0.0", "registry https://pypi.org/simple", (art1_tampered,)
        ),
        "b": dep_audit.Package(
            "b", "PyPI", "b", "1.0.0", "registry https://pypi.org/simple", (art2, art2_extra)
        ),
        "c": dep_audit.Package(
            "c",
            "npm",
            "c",
            "1.0.0",
            "registry https://registry.npmjs.org/",
            (npm_art,),
            has_install_script=True,
        ),
    }
    findings, changed = dep_audit.diff_packages(base, head, "lock")
    rules = {(f.severity, f.rule) for f in findings}
    assert (dep_audit.BLOCK, "lock hash changed without version bump") in rules
    assert (dep_audit.REVIEW, "artifact added without version bump") in rules
    assert (dep_audit.REVIEW, "npm install script added") in rules
    assert len(changed) == 1 and changed[0][1].name == "b"


def test_waivers_strict_schema_duplicate_expiry_and_mal_forbidden() -> None:
    toml_text = """
[[waiver]]
id = "PYSEC-2026-1"
ecosystem = "PyPI"
package = "demo"
version = "1.0.0"
expires = "2027-01-01"
reason = "upstream fix pending"

[[waiver]]
id = "PYSEC-2026-1"
ecosystem = "PyPI"
package = "demo"
version = "1.0.0"
expires = "2027-01-01"
reason = "duplicate"

[[waiver]]
id = "PYSEC-2025-9"
ecosystem = "PyPI"
package = "old"
version = "0.9.0"
expires = "2026-01-01"
reason = "stale"

[[waiver]]
id = "MAL-2026-999"
ecosystem = "PyPI"
package = "evil"
version = "1.0.0"
expires = "2027-01-01"
reason = "should never be allowed"
"""
    active, findings = dep_audit.parse_waivers_text(toml_text, "waivers.toml", date(2026, 12, 12))
    assert ("PYSEC-2026-1", "PyPI", "demo", "1.0.0") in active
    rules = {(f.severity, f.rule) for f in findings}
    assert (dep_audit.BLOCK, "duplicate waiver") in rules
    assert (dep_audit.REVIEW, "expired waiver") in rules
    assert (dep_audit.BLOCK, "malicious package waiver forbidden") in rules


def test_osv_pagination_and_truncated_response_fails_closed() -> None:
    art = dep_audit.Artifact(
        "https://files.pythonhosted.org/demo-1.0.0.whl", VALID_SHA256, "demo-1.0.0.whl"
    )
    pkg = dep_audit.Package(
        "k", "PyPI", "demo", "1.0.0", "registry https://pypi.org/simple", (art,)
    )

    # Truncated response (0 results for 1 query) must mark incomplete without
    # masquerading as a confirmed BLOCK (so daily sync won't overwrite alerts).
    with patch.object(dep_audit, "_http_json", return_value={"results": []}):
        findings, incomplete = dep_audit.check_osv([pkg], {})
    assert incomplete is True
    assert findings[0].severity == dep_audit.REVIEW
    assert findings[0].rule == "osv incomplete response"

    # Malformed vuln entry must also mark incomplete rather than skipping silently.
    with patch.object(dep_audit, "_http_json", return_value={"results": [{"vulns": [123]}]}):
        findings_bad, inc_bad = dep_audit.check_osv([pkg], {})
    assert inc_bad is True
    assert findings_bad[0].rule == "osv malformed response"

    # Pagination follows next_page_token and collects vulns from page 2.
    pages = [
        {"results": [{"vulns": [], "next_page_token": "tok-2"}]},
        {"results": [{"vulns": [{"id": "PYSEC-2026-77"}]}]},
    ]
    with patch.object(dep_audit, "_http_json", side_effect=pages):
        findings, incomplete = dep_audit.check_osv([pkg], {})
    assert incomplete is False
    assert len(findings) == 1
    assert "PYSEC-2026-77" in findings[0].detail


def test_pypi_provenance_slash_url_digest_check_and_yank() -> None:
    old_art = dep_audit.Artifact(
        "https://files.pythonhosted.org/demo-1.0.0.whl",
        VALID_SHA256,
        "demo-1.0.0.whl",
        datetime(2026, 10, 1, tzinfo=UTC),
    )
    new_art1 = dep_audit.Artifact(
        "https://files.pythonhosted.org/demo-1.0.1-a.whl",
        VALID_SHA256,
        "demo-1.0.1-a.whl",
        datetime(2026, 12, 10, tzinfo=UTC),
    )
    new_art2 = dep_audit.Artifact(
        "https://files.pythonhosted.org/demo-1.0.1-b.whl",
        VALID_SHA256_2,
        "demo-1.0.1-b.whl",
        datetime(2026, 12, 10, tzinfo=UTC),
    )
    old = dep_audit.Package(
        "o", "PyPI", "demo", "1.0.0", "registry https://pypi.org/simple", (old_art,)
    )
    new = dep_audit.Package(
        "n", "PyPI", "demo", "1.0.1", "registry https://pypi.org/simple", (new_art1, new_art2)
    )

    fake_pypi = {
        "info": {"yanked": False},
        "urls": [
            {
                "filename": "demo-1.0.1-a.whl",
                "url": "https://files.pythonhosted.org/other-path/demo-1.0.1-a.whl",
                "yanked": True,
                "yanked_reason": "corrupt wheel",
                "digests": {"sha256": "c" * 64},
                "upload_time_iso_8601": "2026-12-10T00:00:00Z",
            },
            {
                "filename": "demo-1.0.1-b.whl",
                "url": "https://files.pythonhosted.org/demo-1.0.1-b.whl",
                "yanked": False,
                "digests": {"sha256": "b" * 64},
                "upload_time_iso_8601": "2026-12-10T00:00:00Z",
            },
        ],
    }
    with patch.object(dep_audit, "_fetch_pypi_release", return_value=(new, fake_pypi, None)):
        meta_findings, meta_map, inc = dep_audit.check_pypi_metadata([new], verify_digests=True)
    assert inc is False
    meta_rules = {(f.severity, f.rule) for f in meta_findings}
    assert (dep_audit.BLOCK, "yanked release") in meta_rules
    assert (dep_audit.BLOCK, "artifact url mismatch") in meta_rules
    assert (dep_audit.BLOCK, "artifact digest mismatch") in meta_rules

    seen_urls: list[str] = []

    def fake_status(url: str) -> int:
        seen_urls.append(url)
        return 404 if "demo-1.0.1-b.whl" in url else 200

    with patch.object(dep_audit, "_http_status", side_effect=fake_status):
        sig_findings, sig_inc = dep_audit.check_changed_release_signals(
            [(old, new)],
            min_age_days=10,
            now=datetime(2026, 12, 12, tzinfo=UTC),
            online=True,
            pypi_metadata=meta_map,
        )
    assert sig_inc is False
    assert all(u.endswith("/provenance") for u in seen_urls)
    assert any("demo-1.0.1-b.whl/provenance" in u for u in seen_urls)
    sig_rules = {f.rule for f in sig_findings}
    assert "young release" in sig_rules
    assert "provenance dropped" in sig_rules


def test_pr_diff_prevents_self_waive_and_exercises_osv_on_waiver_edits(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='x'\nversion='0.0.0'\n", encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text(
        f"""
[[package]]
name = "demo"
version = "1.0.0"
source = {{ registry = "https://pypi.org/simple" }}
sdist = {{ url = "https://files.pythonhosted.org/packages/demo-1.0.0.tar.gz", hash = "{VALID_SHA256}", upload-time = "2026-01-01T00:00:00Z" }}
""",
        encoding="utf-8",
    )
    git("add", ".")
    git("commit", "-m", "base")

    # 1. PR adds a valid waiver for an already-locked unchanged package -> passes with REVIEW.
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "dep-audit-waivers.toml").write_text(
        """
[[waiver]]
id = "PYSEC-2026-5"
ecosystem = "PyPI"
package = "demo"
version = "1.0.0"
expires = "2027-01-01"
reason = "upstream fix pending"
""",
        encoding="utf-8",
    )
    git("add", ".")
    git("commit", "-m", "waive existing")

    with patch.object(
        dep_audit,
        "_http_json",
        return_value={"results": [{"vulns": [{"id": "PYSEC-2026-5"}]}]},
    ):
        summary = dep_audit.run_audit(tmp_path, online=True, diff_base="HEAD~1", head_rev="HEAD")
    rules = {(f.severity, f.rule) for f in summary.findings}
    assert (dep_audit.REVIEW, "waivers modified") in rules
    assert not any(f.severity == dep_audit.BLOCK for f in summary.findings)

    # 2. PR bumps demo to 1.0.1 AND tries to self-waive 1.0.1 -> BLOCKED because base had no waiver.
    (tmp_path / "uv.lock").write_text(
        f"""
[[package]]
name = "demo"
version = "1.0.1"
source = {{ registry = "https://pypi.org/simple" }}
sdist = {{ url = "https://files.pythonhosted.org/packages/demo-1.0.1.tar.gz", hash = "{VALID_SHA256_2}", upload-time = "2026-01-01T00:00:00Z" }}
""",
        encoding="utf-8",
    )
    (tmp_path / ".github" / "dep-audit-waivers.toml").write_text(
        """
[[waiver]]
id = "PYSEC-2026-9"
ecosystem = "PyPI"
package = "demo"
version = "1.0.1"
expires = "2027-01-01"
reason = "self-waive attempt"
""",
        encoding="utf-8",
    )
    git("add", ".")
    git("commit", "-m", "bump and self-waive")

    fake_pypi = {
        "info": {"yanked": False},
        "urls": [
            {
                "filename": "demo-1.0.1.tar.gz",
                "url": "https://files.pythonhosted.org/packages/demo-1.0.1.tar.gz",
                "yanked": False,
                "digests": {"sha256": "b" * 64},
                "upload_time_iso_8601": "2026-01-01T00:00:00Z",
            }
        ],
    }
    with (
        patch.object(
            dep_audit,
            "_http_json",
            return_value={"results": [{"vulns": [{"id": "PYSEC-2026-9"}]}]},
        ),
        patch.object(
            dep_audit, "_fetch_pypi_release", side_effect=lambda pkg: (pkg, fake_pypi, None)
        ),
        patch.object(dep_audit, "_pypi_package_provenance", return_value=(False, [])),
    ):
        summary2 = dep_audit.run_audit(tmp_path, online=True, diff_base="HEAD~1", head_rev="HEAD")
    rules2 = {(f.severity, f.rule) for f in summary2.findings}
    assert (dep_audit.BLOCK, "known vulnerability") in rules2


def test_local_composite_action_resolution_and_base_workspace_policy(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='x'\nversion='0.0.0'\n", encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")

    # PR tries to add a workspace member for a local package AND adds a workflow
    # calling a local composite action outside .github/actions that uses an unpinned action.
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='x'\nversion='0.0.0'\n[tool.uv.workspace]\nmembers=['vendor/evil']\n",
        encoding="utf-8",
    )
    (tmp_path / "uv.lock").write_text(
        '[[package]]\nname = "evil"\nversion = "1.0.0"\nsource = { directory = "vendor/evil" }\n',
        encoding="utf-8",
    )
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "t.yaml").write_text(
        "jobs:\n  j:\n    steps:\n      - uses: ./custom/act\n", encoding="utf-8"
    )
    (tmp_path / "custom" / "act").mkdir(parents=True)
    (tmp_path / "custom" / "act" / "action.yml").write_text(
        "runs:\n  using: composite\n  steps:\n    - uses: unpinned/action@v1\n", encoding="utf-8"
    )
    git("add", ".")
    git("commit", "-m", "pr")

    summary = dep_audit.run_audit(tmp_path, online=False, diff_base="HEAD~1", head_rev="HEAD")
    rules = {(f.severity, f.rule) for f in summary.findings}
    assert (dep_audit.BLOCK, "foreign package source") in rules
    assert (dep_audit.BLOCK, "unpinned github action") in rules


def test_offline_repo_audit_passes_on_current_tree() -> None:
    summary = dep_audit.run_audit(ROOT, online=False)
    assert summary.pypi_count > 100
    assert summary.npm_count > 10
    assert summary.action_count > 5
    assert summary.docker_count >= 1
    assert [f for f in summary.findings if f.severity == dep_audit.BLOCK] == []
