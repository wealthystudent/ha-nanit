"""Tests for tools/dep_audit.py."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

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
name = "ruff"
version = "0.9.0"
source = {{ registry = "https://pypi.org/simple", editable = "." }}
sdist = {{ url = "https://evil.example/ruff-0.9.0.tar.gz", hash = "{VALID_SHA256}" }}

[[package]]
name = "aiohttp"
version = "3.13.1"
source = {{ registry = "https://pypi.org/simple" }}
sdist = {{ url = "http://evil.example/aiohttp-3.13.1.tar.gz", hash = "md5:123" }}
"""
    pkgs = dep_audit.parse_uv_lock(lock, workspace_paths={".", "packages/aionanit"})
    assert len(pkgs) == 5
    aiohttp_versions = {p.version for p in pkgs.values() if p.name == "aiohttp"}
    assert aiohttp_versions == {"3.13.0", "3.13.1"}
    assert any(p.local for p in pkgs.values() if p.name == "aionanit")
    assert all(not p.local for p in pkgs.values() if p.name == "sneaky")
    # uv installs a mixed source from the registry, so it is never local.
    assert all(not p.local for p in pkgs.values() if p.name == "ruff")

    findings = dep_audit.check_lockfile_integrity(pkgs, {}, None)
    rules = {f.rule for f in findings}
    assert "foreign package source" in rules
    assert "foreign artifact url" in rules
    assert "invalid package hash" in rules
    assert any("sneaky" in f.detail for f in findings)
    assert any(f.rule == "foreign package source" and "ruff" in f.detail for f in findings)
    assert any(f.rule == "foreign artifact url" and "ruff" in f.detail for f in findings)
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

    # npm swaps the lockfile's registry host for a configured one and coerces many
    # spellings, so frontend/.npmrc may only hold comments and `ignore-scripts=true`,
    # and the finding never quotes the line.
    for override in (
        "registry=https://u:tok@npm.evil.example/",
        "@lit:registry = 'https://x.example'",
        '"registry"=https://npm.evil.example/',
        '"\\u0072egistry"=https://npm.evil.example/',
        "[section]",
        "Ignore-Scripts=true",
        "ignore-scripts=false",
        "ignore-scripts=true # x",
        "ignore-scripts",
        "ignore-scripts=",
        "# evil\u2028registry=https://npm.evil.example/",
    ):
        found = dep_audit.check_lockfile_integrity({}, {}, f"ignore-scripts=true\n{override}\n")
        assert [(f.severity, f.rule) for f in found] == [
            (dep_audit.BLOCK, "unexpected npm setting")
        ], override
        assert "evil" not in found[0].detail
    assert dep_audit.check_lockfile_integrity({}, {}, "# c\n; d\n\nignore-scripts=true\r\n") == []
    # npm splits lines on CR and LF only, so a Unicode separator can't add a line.
    assert not dep_audit._effective_npmrc_ignore_scripts(
        "ignore-scripts=f\u2028ignore-scripts=true"
    )

    npmrc = "ignore-scripts=true # ok\n# comment\nignore-scripts=false ; override\n"
    findings = dep_audit.check_lockfile_integrity({}, pkgs, npmrc, has_npm_shrinkwrap=True)
    rules = {(f.severity, f.rule) for f in findings}
    assert (dep_audit.BLOCK, "unexpected npm-shrinkwrap.json") in rules
    assert (dep_audit.BLOCK, "foreign or mismatched npm tarball") in rules
    assert (dep_audit.BLOCK, "missing resolved url") in rules
    assert (dep_audit.BLOCK, "npm scripts allowed") in rules

    clean_pkgs = {k: pkgs[k] for k in ("node_modules/lit", "node_modules/@rollup/plugin-terser")}
    assert (
        dep_audit.check_lockfile_integrity({}, clean_pkgs, "# no scripts\nignore-scripts=true\n")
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
    actions, images, local_actions, local_dfs = dep_audit.parse_workflow_refs(
        ".github/workflows/ci.yaml", wf
    )
    assert local_actions == ["local-actions/helper"]
    assert local_dfs == []
    assert not any("decoy" in a.raw for a in actions)
    assert not any("decoy" in i.image for i in images)

    action_findings = dep_audit.check_workflow_pins(actions, allowlist)
    assert len(action_findings) == 1
    assert "evil/action@v1" in action_findings[0].detail

    image_findings = dep_audit.check_docker_images(images)
    assert len(image_findings) == 3
    assert all(f.severity == dep_audit.BLOCK for f in image_findings)

    # A container set by an expression is picked at run time, so it blocks.
    expr = "jobs:\n  a:\n    container: ${{ matrix.image }}\n"
    expr_images = dep_audit.parse_workflow_refs(".github/workflows/x.yaml", expr)[1]
    assert [i.image for i in expr_images] == ["${{ matrix.image }}"]
    assert dep_audit.check_docker_images(expr_images)[0].severity == dep_audit.BLOCK
    for split in (
        "jobs:\n  a:\n    container: {\n      image: example/build:latest\n    }\n",
        "jobs:\n  a:\n    container: >-\n      example/build:latest\n",
        "jobs:\n  a:\n    container:\n      image: |\n        example/build:latest\n",
    ):
        split_images = dep_audit.parse_workflow_refs(".github/workflows/x.yaml", split)[1]
        assert [i.image for i in split_images] == [dep_audit.UNREAD_IMAGE], split
        assert dep_audit.check_docker_images(split_images)[0].severity == dep_audit.BLOCK
    # A Docker action builds a local Dockerfile; `docker://` (any case) names an image directly.
    docker_action = "runs:\n  using: docker\n  image: Dockerfile\n"
    _, da_images, _, da_dfs = dep_audit.parse_workflow_refs("a/action.yml", docker_action)
    assert da_images == []
    assert da_dfs == ["Dockerfile"]
    docker_image = "runs:\n  using: docker\n  image: DOCKER://example/x:latest\n"
    assert [i.image for i in dep_audit.parse_workflow_refs("a/action.yml", docker_image)[1]] == [
        "example/x:latest"
    ]
    uses_mixed_docker = "jobs:\n  a:\n    steps:\n      - uses: Docker://alpine:3.20\n"
    assert [i.image for i in dep_audit.parse_workflow_refs("w.yaml", uses_mixed_docker)[1]] == [
        "alpine:3.20"
    ]
    # An action input named `image` or `container` isn't a job container.
    for name in ("image", "container"):
        action_input = (
            f"jobs:\n  a:\n    steps:\n      - uses: ./x\n        with:\n          {name}: |\n"
            "            a\n"
        )
        assert dep_audit.parse_workflow_refs(".github/workflows/x.yaml", action_input)[1] == []


def test_report_is_not_read_as_workflow_commands(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    hostile = dep_audit.Finding(dep_audit.BLOCK, "r", "w", "x\r\n::add-mask::y\n::warning::z")
    summary = dep_audit.AuditSummary(0, 0, 0, 0, 0, (hostile,))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    with patch.object(dep_audit, "run_audit", return_value=summary):
        assert dep_audit.main(["--repo", "."]) == 1
    secret = dep_audit.Finding(
        dep_audit.BLOCK,
        "r",
        "w",
        'registry=https://u:tok@x.example/n?k=tok {"url": "http://a:b@h/p"}',
    )
    assert "tok" not in dep_audit.format_markdown(
        dep_audit.AuditSummary(0, 0, 0, 0, 0, (secret,)), mode="full", online=False
    )
    assert dep_audit._redact_urls(secret.detail).endswith('{"url": "http://***@h/p"}')
    assert dep_audit._redact_urls("https://u'x:tok@h/p?k=tok'") == "https://***@h/p?..."
    assert dep_audit._redact_urls("https://u:p@ss@h/p") == "https://***@h/p"
    # An `@` in the query or fragment isn't userinfo.
    for url in ("https://h?k=tok@x", "https://h#tok@x", "https://h/p?k=tok@x"):
        assert "tok" not in dep_audit._redact_urls(url), url
    hostile = dep_audit.Finding(
        dep_audit.BLOCK, "r", "w", "yanked\n## hi @someone [x](http://e) | a"
    )
    report = dep_audit.format_markdown(
        dep_audit.AuditSummary(0, 0, 0, 0, 0, (hostile,)), mode="full", online=False
    )
    row = next(line for line in report.splitlines() if "yanked" in line)
    assert row.endswith("| `yanked ## hi @someone [x](http://e) \\| a` |")
    lines = capsys.readouterr().out.splitlines()
    token = lines[0].removeprefix("::stop-commands::")
    assert len(token) == 32
    end = lines.index(f"::{token}::")
    assert any("::add-mask::y" in line for line in lines[1:end])
    # Annotations come after commands are back on, with line breaks escaped.
    assert lines[end + 1 :] == [
        "::error title=Dependency Audit::r (w): x%0D%0A::add-mask::y%0A::warning::z"
    ]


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
    assert [(f.severity, f.rule) for f in findings] == [
        (dep_audit.BLOCK, "unpinned container image"),
        (dep_audit.BLOCK, "container image without digest"),
    ]

    # Release gates rebuild older tags whose dev image still floats.
    advisory = dep_audit.check_docker_images(refs, dev_floating=dep_audit.REVIEW)
    assert [f.severity for f in advisory] == [dep_audit.REVIEW, dep_audit.REVIEW]

    # Inline service mappings are valid Compose and must not hide an image.
    for inline in (
        "services:\n  a: {image: example/ha:stable}\n",
        "services: {a: {image: 'example/ha:stable'}}\n",
    ):
        inline_refs = dep_audit.parse_docker_compose_images("dev/docker-compose.yml", inline)
        assert [r.image for r in inline_refs] == ["example/ha:stable"]
        assert dep_audit.check_docker_images(inline_refs)[0].severity == dep_audit.BLOCK

    # Only a service's own image counts, not an `image` build arg or label.
    pinned = "example/ha:1@sha256:" + "a" * 64
    for nested in (
        f"services:\n  a: {{image: '{pinned}', build: {{args: {{image: x:latest}}}}}}\n",
        f"services: {{a: {{image: {pinned}, labels: {{image: dev}}}}}}\n",
        f"services:\n  a:\n    image: {pinned}\n    build:\n      args: {{image: x:latest}}\n",
        f"services:\n  a:\n    image: {pinned}\n    labels:\n      image: x:latest\n",
        f"services:\n  a:\n    {{image: {pinned}, labels: {{image: dev}}}}\n",
    ):
        nested_refs = dep_audit.parse_docker_compose_images("dev/docker-compose.yml", nested)
        assert [r.image for r in nested_refs] == [pinned], nested
        assert dep_audit.check_docker_images(nested_refs) == []

    # Anchors keep the mapping path, and a whole-document flow mapping is read too.
    for anchored in (
        "services:\n  a: &svc\n    image: example/ha:stable\n",
        "services:\n  a: &svc {image: example/ha:stable}\n",
        f"services:\n  a:\n    image: {pinned}\n    labels: &l\n      image: x:latest\n"
        "  b:\n    image: example/ha:stable\n",
        "{services: {a: {image: example/ha:stable, labels: {image: x:latest}}}}\n",
        "services:\n  a: {image: example/ha:stable, labels: &l {image: x:latest}}\n",
        "services: {a: &s {image: example/ha:stable, labels: &l {image: x:latest}}}\n",
        "services:\n  a:\n    image: example/ha:stable\n    command: &c |\n      image: x:latest\n",
    ):
        anchored_refs = dep_audit.parse_docker_compose_images("dev/docker-compose.yml", anchored)
        assert "example/ha:stable" in [r.image for r in anchored_refs], anchored
        assert "x:latest" not in [r.image for r in anchored_refs], anchored

    # An image written as a block scalar isn't read, so it blocks as unpinned.
    folded = "services:\n  a:\n    image: >-\n      example/ha:stable\n"
    folded_refs = dep_audit.parse_docker_compose_images("dev/docker-compose.yml", folded)
    assert len(folded_refs) == 1
    assert dep_audit.check_docker_images(folded_refs)[0].severity == dep_audit.BLOCK

    # An indentation indicator may come before the chomping indicator.
    for header in ("|2-", "|-2", ">2+"):
        scalar = f"services:\n  a:\n    image: {header}\n      example/ha:stable\n"
        scalar_refs = dep_audit.parse_docker_compose_images("dev/docker-compose.yml", scalar)
        assert len(scalar_refs) == 1, header
        assert dep_audit.check_docker_images(scalar_refs)[0].severity == dep_audit.BLOCK
    script = "jobs:\n  a:\n    steps:\n      - run: |2-\n          uses: evil/action@v1\n"
    assert dep_audit.parse_workflow_refs(".github/workflows/x.yaml", script)[0] == []

    # An interpolated image is picked at run time, so it blocks even with a digest.
    for interpolated in (
        "example/ha:${HA_TAG:-stable}",
        "example/ha:${HA_TAG}",
        "${HA_IMAGE}",
        f"${{HA_IMAGE:-{pinned}}}",
        f"example/ha:$TAG@sha256:{'a' * 64}",
    ):
        text = f"services:\n  a:\n    image: {interpolated}\n"
        refs_i = dep_audit.parse_docker_compose_images("dev/docker-compose.yml", text)
        assert [r.image for r in refs_i] == [interpolated]
        found = dep_audit.check_docker_images(refs_i)
        assert [f.severity for f in found] == [dep_audit.BLOCK], interpolated
        assert "interpolation" in found[0].detail
        lenient = dep_audit.check_docker_images(refs_i, dev_floating=dep_audit.REVIEW)
        assert [f.severity for f in lenient] == [dep_audit.REVIEW]

    # Flow YAML the parser can't read still has its images checked, and never hangs.
    unread = dep_audit.UNREAD_IMAGE
    for broken in (
        "services:\n  a: {image: example/ha:stable, labels: {x: 1}\n",
        "services:\n  a: {image: example/ha:stable, x: ]}\n",
        "services:\n  a: {image: example/ha:stable, x: [1}\n",
    ):
        broken_refs = dep_audit.parse_docker_compose_images("dev/docker-compose.yml", broken)
        assert [r.image for r in broken_refs] == ["example/ha:stable", unread], broken

    # A flow mapping split across lines, or an image on the next line, isn't read,
    # so it blocks instead of hiding the image.
    for split in (
        "services:\n  a: {\n    image: example/ha:stable\n  }\n",
        f"services:\n  a: {{image: {pinned},\n      labels: {{}}}}\n",
        "services:\n  a:\n    image:\n      example/ha:stable\n",
    ):
        split_refs = dep_audit.parse_docker_compose_images("dev/docker-compose.yml", split)
        assert unread in [r.image for r in split_refs], split
        assert dep_audit.BLOCK in [f.severity for f in dep_audit.check_docker_images(split_refs)]

    # A service can inherit its image through a merge key or an alias.
    base = "x-base: &base\n  image: example/ha:stable\n"
    for inherited in (
        base + "services:\n  a:\n    <<: *base\n",
        base + "services:\n  a:\n    restart: always\n    <<: [*base]\n",
        base + "services:\n  a: *base\n",
        base + "services:\n  a: {<<: *base}\n",
        base + "services: {a: *base}\n",
        "x-all: &all\n  a:\n    image: example/ha:stable\nservices: *all\n",
    ):
        inherited_refs = dep_audit.parse_docker_compose_images("dev/docker-compose.yml", inherited)
        assert [r.image for r in inherited_refs] == [unread], inherited
        assert dep_audit.check_docker_images(inherited_refs)[0].severity == dep_audit.BLOCK
    extended = "services:\n  a:\n    extends: {file: other.yml, service: a}\n"
    for text in (
        extended,
        "services:\n  a: {extends: {file: other.yml, service: a}}\n",
        "include:\n  - other.yml\nservices:\n  b:\n    build: .\n",
        "{include: [other.yml]}\n",
    ):
        extended_refs = dep_audit.parse_docker_compose_images("dev/docker-compose.yml", text)
        assert [r.image for r in extended_refs] == [unread], text
    # A service's own image wins over a merged one, so it is read as usual.
    for own in (
        base + f"services:\n  a:\n    <<: *base\n    image: {pinned}\n",
        base + f"services:\n  a: {{<<: *base, image: {pinned}}}\n",
    ):
        own_refs = dep_audit.parse_docker_compose_images("dev/docker-compose.yml", own)
        assert [r.image for r in own_refs] == [pinned], own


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

    # A confirmed advisory survives a later request failing.
    failing = [
        {"results": [{"vulns": [{"id": "MAL-2026-3"}], "next_page_token": "tok-2"}]},
        OSError("connection reset"),
    ]
    with patch.object(dep_audit, "_http_json", side_effect=failing):
        findings, incomplete = dep_audit.check_osv([pkg], {})
    assert incomplete is True
    assert {(f.severity, f.rule) for f in findings} == {
        (dep_audit.REVIEW, "osv unreachable"),
        (dep_audit.BLOCK, "malicious package"),
    }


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


# The waiver fixtures below expire on 2027-01-01, so these audits run at a fixed time.
FIXED_NOW = datetime(2026, 12, 12, tzinfo=UTC)


def test_pr_diff_prevents_self_waive_and_exercises_osv_on_waiver_edits(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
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
        summary = dep_audit.run_audit(
            tmp_path, online=True, diff_base="HEAD~1", head_rev="HEAD", now=FIXED_NOW
        )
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
        summary2 = dep_audit.run_audit(
            tmp_path, online=True, diff_base="HEAD~1", head_rev="HEAD", now=FIXED_NOW
        )
    rules2 = {(f.severity, f.rule) for f in summary2.findings}
    assert (dep_audit.BLOCK, "known vulnerability") in rules2


def test_local_composite_action_resolution_and_base_workspace_policy(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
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


def test_pr_diff_only_blocks_a_floating_dev_image_the_pr_changes(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    def image_severities() -> set[str]:
        summary = dep_audit.run_audit(tmp_path, online=False, diff_base="HEAD~1", head_rev="HEAD")
        return {f.severity for f in summary.findings if f.rule == "unpinned container image"}

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='x'\nversion='0.0.0'\n", encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    (tmp_path / "dev").mkdir()
    compose = tmp_path / "dev" / "docker-compose.yml"
    compose.write_text("services:\n  ha:\n    image: example/ha:stable\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")

    # A stale PR head that leaves the compose file alone merges main's copy of it.
    (tmp_path / "README.md").write_text("x\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "unrelated")
    assert image_severities() == {dep_audit.REVIEW}

    # A PR that changes the image is still held to the pin.
    compose.write_text("services:\n  ha:\n    image: example/ha:beta\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "float")
    assert image_severities() == {dep_audit.BLOCK}


def test_pr_diff_only_blocks_npm_scripts_when_the_pr_changes_npmrc(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    def scripts_severities(*, diff: bool = False, advisory: bool = False) -> set[str]:
        summary = dep_audit.run_audit(
            tmp_path,
            online=False,
            diff_base="HEAD~1" if diff else None,
            head_rev="HEAD" if diff else None,
            dev_images_advisory=advisory,
        )
        return {f.severity for f in summary.findings if f.rule == "npm scripts allowed"}

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='x'\nversion='0.0.0'\n", encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "package-lock.json").write_text(
        json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {
                    "": {"name": "card"},
                    "node_modules/lit": {
                        "version": "3.3.1",
                        "resolved": "https://registry.npmjs.org/lit/-/lit-3.3.1.tgz",
                        "integrity": VALID_SRI,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    git("add", ".")
    git("commit", "-m", "base without npmrc")

    # A stale head or a release gate on an older tag has no npmrc of its own.
    (tmp_path / "README.md").write_text("x\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "unrelated")
    assert scripts_severities(diff=True) == {dep_audit.REVIEW}
    assert scripts_severities(advisory=True) == {dep_audit.REVIEW}
    assert scripts_severities() == {dep_audit.BLOCK}

    # A PR that turns scripts off in the npmrc is held to it.
    (tmp_path / "frontend" / ".npmrc").write_text("ignore-scripts=false\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "allow scripts")
    assert scripts_severities(diff=True) == {dep_audit.BLOCK}


def test_symlinked_npmrc_blocks(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    def npmrc_findings(**kwargs: str) -> set[tuple[str, str]]:
        summary = dep_audit.run_audit(tmp_path, online=False, **kwargs)
        return {(f.severity, f.detail) for f in summary.findings if f.where == "frontend/.npmrc"}

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='x'\nversion='0.0.0'\n", encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / ".npmrc").write_text("ignore-scripts=true\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")
    assert npmrc_findings() == set()

    # The link's text reads as the allowed line, but npm reads the target.
    (tmp_path / "ignore-scripts=true").write_text("registry=https://x.example/\n", "utf-8")
    (tmp_path / "frontend" / ".npmrc").unlink()
    (tmp_path / "frontend" / ".npmrc").symlink_to("../ignore-scripts=true")
    git("add", "-A")
    git("commit", "-m", "link")
    symlink = (dep_audit.BLOCK, "is a symlink")
    assert symlink in npmrc_findings(diff_base="HEAD~1", head_rev="HEAD")
    assert symlink in npmrc_findings()

    # A symlinked compose file or dev/ hides the image Compose would run, and
    # blocks on release gates too.
    def image_blocks(
        diff_base: str | None = None,
        head_rev: str | None = None,
        dev_images_advisory: bool = False,
    ) -> set[str]:
        summary = dep_audit.run_audit(
            tmp_path,
            online=False,
            diff_base=diff_base,
            head_rev=head_rev,
            dev_images_advisory=dev_images_advisory,
        )
        return {
            f.where
            for f in summary.findings
            if f.rule == "symlinked compose file" and f.severity == dep_audit.BLOCK
        }

    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "docker-compose.yml").write_text(
        "services:\n  ha:\n    image: example/ha:stable\n", encoding="utf-8"
    )
    (tmp_path / "dev").mkdir()
    (tmp_path / "dev" / "docker-compose.yml").symlink_to("../elsewhere/docker-compose.yml")
    git("add", "-A")
    git("commit", "-m", "compose link")
    assert "dev/docker-compose.yml" in image_blocks()
    assert "dev/docker-compose.yml" in image_blocks(dev_images_advisory=True)
    (tmp_path / "dev" / "docker-compose.yml").unlink()
    (tmp_path / "dev").rmdir()
    (tmp_path / "dev").symlink_to("elsewhere")
    git("add", "-A")
    git("commit", "-m", "dev link")
    assert "dev" in image_blocks()
    # Nothing behind a symlinked dev/ is read, so only the link is reported.
    (tmp_path / "elsewhere" / "docker-compose.dev.yml").write_bytes(b"\xff\xfe")
    assert image_blocks() == {"dev"}

    # A dangling compose link still blocks in full mode.
    (tmp_path / "dev").unlink()
    (tmp_path / "dev").mkdir()
    (tmp_path / "dev" / "docker-compose.yml").symlink_to("../missing.yml")
    git("add", "-A")
    git("commit", "-m", "dangling link")
    assert "dev/docker-compose.yml" in image_blocks()


def test_symlinked_workflow_files_block(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    def link_blocks(**kwargs: str) -> set[str]:
        summary = dep_audit.run_audit(tmp_path, online=False, **kwargs)
        return {
            f.where
            for f in summary.findings
            if f.rule == "symlinked workflow file" and f.severity == dep_audit.BLOCK
        }

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='x'\nversion='0.0.0'\n", encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yaml").write_text(
        "jobs:\n  a:\n    steps:\n      - uses: ./local-action\n", encoding="utf-8"
    )
    (tmp_path / "local-action").mkdir()
    (tmp_path / "local-action" / "action.yml").write_text(
        "runs:\n  using: composite\n  steps: []\n", encoding="utf-8"
    )
    git("add", ".")
    git("commit", "-m", "base")
    assert link_blocks() == set()

    # A local action manifest that is a symlink, or sits under one.
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "action.yml").write_text(
        "runs:\n  using: composite\n  steps:\n    - uses: evil/x@main\n", encoding="utf-8"
    )
    (tmp_path / "local-action" / "action.yml").unlink()
    (tmp_path / "local-action" / "action.yml").symlink_to("../hidden/action.yml")
    git("add", "-A")
    git("commit", "-m", "manifest link")
    assert "local-action/action.yml" in link_blocks()

    (tmp_path / "local-action" / "action.yml").unlink()
    (tmp_path / "local-action").rmdir()
    (tmp_path / "local-action").symlink_to("hidden")
    git("add", "-A")
    git("commit", "-m", "action dir link")
    assert "local-action/action.yml" in link_blocks()

    # A workflow file that is a symlink, dangling or not.
    (workflows / "linked.yaml").symlink_to("../../missing.yaml")
    git("add", "-A")
    git("commit", "-m", "workflow link")
    assert ".github/workflows/linked.yaml" in link_blocks()

    # A redundant `./a//./b` spelling still reaches the linked manifest.
    (workflows / "ci.yaml").write_text(
        "jobs:\n  a:\n    steps:\n      - uses: .//local-action/.\n", encoding="utf-8"
    )
    git("add", "-A")
    git("commit", "-m", "odd spelling")
    assert "local-action/action.yml" in link_blocks()
    (workflows / "ci.yaml").write_text(
        "jobs:\n  a:\n    steps:\n      - uses: ./local-action\n", encoding="utf-8"
    )

    # A non-ASCII workflow name is still read from the tree.
    (workflows / "linked.yaml").unlink()
    (workflows / "caf\u00e9.yaml").write_text(
        "jobs:\n  a:\n    steps:\n      - uses: evil/x@main\n", encoding="utf-8"
    )
    git("add", "-A")
    git("commit", "-m", "non-ascii workflow")
    summary = dep_audit.run_audit(tmp_path, online=False, diff_base="HEAD~1", head_rev="HEAD")
    assert any(
        f.rule == "unpinned github action" and f.where.startswith(".github/workflows/caf")
        for f in summary.findings
    )
    (workflows / "caf\u00e9.yaml").unlink()

    # A symlinked workflows or actions directory, dangling or not.
    workflows.rename(tmp_path / "real-workflows")
    workflows.symlink_to("../real-workflows")
    (tmp_path / ".github" / "actions").symlink_to("../missing-actions")
    git("add", "-A")
    git("commit", "-m", "directory links")
    assert {".github/workflows", ".github/actions"} <= link_blocks()

    # A symlinked lockfile hides what the installer reads (full/gate mode).
    (tmp_path / "real.lock").write_text("", encoding="utf-8")
    (tmp_path / "uv.lock").unlink()
    (tmp_path / "uv.lock").symlink_to("real.lock")
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "package-lock.json").symlink_to("../missing.json")
    (tmp_path / "binary.json").write_bytes(b"\xff\xfe")
    (tmp_path / "frontend" / "npm-shrinkwrap.json").symlink_to("../binary.json")
    git("add", "-A")
    git("commit", "-m", "lock links")
    summary = dep_audit.run_audit(tmp_path, online=False)
    assert {
        f.where
        for f in summary.findings
        if f.rule == "symlinked lockfile" and f.severity == dep_audit.BLOCK
    } == {"uv.lock", "frontend/package-lock.json", "frontend/npm-shrinkwrap.json"}

    # A PR that turns the linked locks back into files is audited, not crashed.
    for path in ("uv.lock", "frontend/package-lock.json", "frontend/npm-shrinkwrap.json"):
        (tmp_path / path).unlink()
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-m", "real locks")
    summary = dep_audit.run_audit(tmp_path, online=False, diff_base="HEAD~1", head_rev="HEAD")
    assert not any(f.rule == "symlinked lockfile" for f in summary.findings)


def test_local_actions_resolve_like_the_runner(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='x'\nversion='0.0.0'\n", encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yaml").write_text(
        "jobs:\n  a:\n    steps:\n"
        "      - uses: ./\n      - uses: ./named.yml\n      - uses: ./dev/act\n",
        encoding="utf-8",
    )
    composite = "runs:\n  using: composite\n  steps:\n    - uses: evil/{}@main\n"
    (tmp_path / "action.yml").write_text(composite.format("root"), encoding="utf-8")
    (tmp_path / "named.yml").mkdir()
    (tmp_path / "named.yml" / "action.yaml").write_text(composite.format("named"), encoding="utf-8")
    (tmp_path / "dev" / "act").mkdir(parents=True)
    (tmp_path / "dev" / "act" / "action.yml").write_text(
        "runs:\n  using: docker\n  image: docker://alpine:3.20\n", encoding="utf-8"
    )

    # A release gate relaxes dev Compose images only, not a Docker action in dev/.
    summary = dep_audit.run_audit(tmp_path, online=False, dev_images_advisory=True)
    blocks = {(f.rule, f.where) for f in summary.findings if f.severity == dep_audit.BLOCK}
    assert ("unpinned github action", "action.yml:4") in blocks
    assert ("unpinned github action", "named.yml/action.yaml:4") in blocks
    assert ("container image without digest", "dev/act/action.yml:3") in blocks


def test_local_action_traversal_and_dockerfile_from_pins(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='x'\nversion='0.0.0'\n", encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yaml").write_text(
        "jobs:\n  a:\n    steps:\n"
        "      - uses: ./../outside\n"
        "      - uses: ./local-docker\n"
        "      - uses: ./dockerfile-only\n",
        encoding="utf-8",
    )
    (tmp_path / "local-docker").mkdir()
    (tmp_path / "local-docker" / "action.yml").write_text(
        "runs:\n  using: docker\n  image: Dockerfile\n", encoding="utf-8"
    )
    (tmp_path / "local-docker" / "Dockerfile").write_text(
        "\ufeff# syntax=docker/dockerfile:1 extra-arg\n"
        "# escape=`\n"
        "FR`\n"
        "# comment inside continuation\n"
        "OM alpine AS alpine\n"
        "RUN echo ```\n"
        "FROM debian:bookworm\n"
        "COPY --from=alpine /a /b\n"
        "COPY --from=busybox:1.36 /bin/sh /sh\n"
        "RUN --mount=type=bind,from=ubuntu:24.04,source=/x,target=/y true\n"
        "FROM alpine AS final\n"
        "FROM scratch\n",
        encoding="utf-8",
    )
    (tmp_path / "dockerfile-only").mkdir()
    # A directory named action.yml must not suppress the Dockerfile fallback.
    (tmp_path / "dockerfile-only" / "action.yml").mkdir()
    (tmp_path / "dockerfile-only" / "action.yml" / "keep").write_text("", encoding="utf-8")
    (tmp_path / "dockerfile-only" / "dockerfile").write_text(
        "FROM python:3.14-slim\n", encoding="utf-8"
    )

    summary = dep_audit.run_audit(tmp_path, online=False)
    blocks = {(f.rule, f.where) for f in summary.findings if f.severity == dep_audit.BLOCK}
    assert ("local action traversal", "../outside") in blocks
    assert ("container image without digest", "local-docker/Dockerfile:1") in blocks
    assert ("unpinned container image", "local-docker/Dockerfile:3") in blocks
    # Triple trailing escape on line 6 does NOT swallow line 7's FROM.
    assert ("container image without digest", "local-docker/Dockerfile:7") in blocks
    assert ("container image without digest", "local-docker/Dockerfile:9") in blocks
    assert ("container image without digest", "local-docker/Dockerfile:10") in blocks
    # macOS finds the file as "Dockerfile" too, so its case differs there.
    assert ("container image without digest", "dockerfile-only/dockerfile:1") in {
        (rule, where.lower()) for rule, where in blocks
    }
    # Stage alias `alpine` (lines 8 & 11) and `scratch` (line 12) are not flagged.
    assert not any(
        w.endswith(("Dockerfile:8", "Dockerfile:11", "Dockerfile:12")) for _, w in blocks
    )
    # Alternate C-style / JSON BuildKit frontend directives (including leading newline) reject as unreadable.
    assert [
        i.image for i in dep_audit.parse_dockerfile_images("D", "// syntax=x\nFROM scratch\n")
    ] == [dep_audit.UNREAD_IMAGE]
    assert [i.image for i in dep_audit.parse_dockerfile_images("D", '\n\n{"syntax": "x"}\n')] == [
        dep_audit.UNREAD_IMAGE
    ]
    # Numeric stage index is allowed for COPY --from=0, but RUN --mount=...,from=0 is an image ref;
    # quoted mount options with spaces still expose a following from= field, and apostrophes in the
    # shell command after flags do not trigger a false positive.
    mount_df = (
        "# escape=`\n"
        "FROM scratch\n"
        "COPY --from=0 /a /b\n"
        "RUN --mount=type=bind,from=0,target=/x true\n"
        'RUN --mount=type=bind,target="/my`"path",from=busybox:1.36 true\n'
        "RUN --mount=type=cache,target=/tmp/cache true # it's cached\n"
        "RUN -- --mount=type=bind,from=ignored:1 true\n"
    )
    assert [(i.line, i.image) for i in dep_audit.parse_dockerfile_images("D", mount_df)] == [
        (4, "0"),
        (5, "busybox:1.36"),
    ]

    # Also verify git-rev PR mode does not let a directory named action.yml hide Dockerfile.
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
    git("add", ".")
    git("commit", "-m", "base")
    diff_summary = dep_audit.run_audit(tmp_path, online=False, diff_base="HEAD", head_rev="HEAD")
    diff_blocks = {
        (f.rule, f.where) for f in diff_summary.findings if f.severity == dep_audit.BLOCK
    }
    assert ("container image without digest", "dockerfile-only/dockerfile:1") in diff_blocks


def test_gate_holds_back_only_malware_and_tampering(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='x'\nversion='0.0.0'\n", encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text(
        f"""
[[package]]
name = "demo"
version = "1.0.0"
source = {{ registry = "https://pypi.org/simple" }}
wheels = [{{ url = "https://files.pythonhosted.org/demo-1.0.0.whl", hash = "{VALID_SHA256}" }}]
""",
        encoding="utf-8",
    )

    def audit(vuln_id: str, *, gate: bool, yanked: bool = False) -> set[tuple[str, str]]:
        pypi = {
            "info": {"yanked": yanked},
            "urls": [
                {
                    "filename": "demo-1.0.0.whl",
                    "url": "https://files.pythonhosted.org/demo-1.0.0.whl",
                    "yanked": False,
                    "digests": {"sha256": "c" * 64},
                }
            ],
        }
        with (
            patch.object(
                dep_audit, "_http_json", return_value={"results": [{"vulns": [{"id": vuln_id}]}]}
            ),
            patch.object(
                dep_audit,
                "_fetch_pypi_release",
                side_effect=lambda pkg: (pkg, pypi, None),
            ),
        ):
            summary = dep_audit.run_audit(tmp_path, online=True, gate=gate)
        return {(f.severity, f.rule) for f in summary.findings}

    daily = audit("PYSEC-2026-9", gate=False)
    assert (dep_audit.BLOCK, "known vulnerability") in daily
    assert not any(rule == "artifact digest mismatch" for _, rule in daily)

    gate = audit("PYSEC-2026-9", gate=True)
    assert (dep_audit.REVIEW, "known vulnerability") in gate
    assert (dep_audit.BLOCK, "artifact digest mismatch") in gate

    assert (dep_audit.BLOCK, "malicious package") in audit("MAL-2026-1", gate=True)

    assert (dep_audit.BLOCK, "yanked release") in audit("PYSEC-2026-9", gate=False, yanked=True)
    assert (dep_audit.REVIEW, "yanked release") in audit("PYSEC-2026-9", gate=True, yanked=True)


def test_offline_repo_audit_passes_on_current_tree() -> None:
    summary = dep_audit.run_audit(ROOT, online=False)
    assert summary.pypi_count > 100
    assert summary.npm_count > 10
    assert summary.action_count > 5
    assert summary.docker_count >= 1
    assert [f for f in summary.findings if f.severity == dep_audit.BLOCK] == []
