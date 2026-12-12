#!/usr/bin/env python3
"""Verify locked dependencies, workflow pins and container images.

Usage:
  dep_audit.py [--repo DIR] [--online] [--min-age-days N] [--waivers FILE]
               [--markdown-out FILE]
  dep_audit.py --diff BASE [--head REV] [--online] [--min-age-days N]

Modes:
  Full audit (default): verifies every locked PyPI and npm package, GitHub
  Action pin, composite action and dev/workflow container image in the
  repository. With --online, queries OSV (CVEs and OpenSSF MAL-* malware
  reports) and PyPI (yanked releases and digest consistency).

  Diff audit (--diff BASE): compares HEAD with merge-base(BASE, HEAD) and
  checks newly added or bumped packages for:
    - lockfile hash changes without a version bump (block)
    - release age younger than --min-age-days (review)
    - PyPI PEP 740 / npm provenance regressions (review)
    - added npm install scripts, including same-version edits (review)
    - deprecated npm releases (review)
    - GitHub Action commit age when GH_TOKEN is set (review)
  Active waivers in --diff mode are loaded from the trusted base branch, and
  changes to the waiver file itself trigger a full OSV scan.

Exit codes:
  0  Clean audit with complete coverage (may include review findings unless
     --fail-on review is set).
  1  One or more blocking findings (or review findings with --fail-on review).
  2  Incomplete online coverage (e.g. unreachable registry or OSV outage).

Standard library only so CI and local hooks can run it with `python3 -I`
without importing code from the scanned tree.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

BLOCK = "block"
REVIEW = "review"

PYPI_REGISTRY = "https://pypi.org/simple"
PYPI_FILES_HOST = "files.pythonhosted.org"
NPM_REGISTRY = "https://registry.npmjs.org/"
OSV_BATCH_URL = "https://api.osv.dev/v1/querybatch"
HTTP_TIMEOUT = 15
DEFAULT_MIN_AGE_DAYS = 10
OSV_BATCH_SIZE = 100
OSV_MAX_PAGES = 10

SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
SRI_HASH_RE = re.compile(r"^sha(?:256|384|512)-[A-Za-z0-9+/]+=*$")
DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}$")
FLOATING_TAGS = {"latest", "stable", "beta", "dev", "edge", "nightly", "main", "master"}
BLOCK_SCALAR_RE = re.compile(r"^[|>][+-]?\d*$")
FLOW_USES_RE = re.compile(r"(?:^|[{,\s])uses\s*:\s*(?:'([^']+)'|\"([^\"]+)\"|([^,}\s#]+))")
FLOW_IMAGE_RE = re.compile(r"(?:^|[{,\s])image\s*:\s*(?:'([^']+)'|\"([^\"]+)\"|([^,}\s#]+))")


@dataclass(frozen=True)
class Artifact:
    url: str
    digest: str
    filename: str
    upload_time: datetime | None = None


@dataclass(frozen=True)
class Package:
    key: str  # unique lock entry key
    ecosystem: str  # "PyPI" or "npm"
    name: str
    version: str
    origin: str
    artifacts: tuple[Artifact, ...]
    has_install_script: bool = False
    local: bool = False
    resolved_missing: bool = False

    @property
    def upload_time(self) -> datetime | None:
        times = [a.upload_time for a in self.artifacts if a.upload_time is not None]
        return max(times) if times else None


@dataclass(frozen=True)
class ActionRef:
    workflow: str
    line: int
    raw: str
    repo: str
    ref: str


@dataclass(frozen=True)
class DockerImageRef:
    file: str
    line: int
    image: str


@dataclass(frozen=True)
class Waiver:
    advisory_id: str
    ecosystem: str
    package: str
    version: str
    expires: date
    reason: str


@dataclass(frozen=True)
class Finding:
    severity: str  # BLOCK or REVIEW
    rule: str
    where: str
    detail: str


@dataclass(frozen=True)
class AuditSummary:
    pypi_count: int
    npm_count: int
    action_count: int
    docker_count: int
    changed_count: int
    findings: tuple[Finding, ...]
    waived_count: int = 0
    incomplete: bool = False


# ─── Git & file helpers ──────────────────────────────────────────────


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout


def _read_tree_file(repo: Path, rev: str | None, rel_path: str) -> str | None:
    if rev is None:
        path = repo / rel_path
        return path.read_text(encoding="utf-8") if path.is_file() else None
    result = subprocess.run(
        ["git", "-C", str(repo), "show", f"{rev}:{rel_path}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return result.stdout if result.returncode == 0 else None


def _list_tree_files(
    repo: Path, rev: str | None, directory: str, *, recursive: bool = False
) -> list[str]:
    if rev is None:
        base = repo / directory
        if not base.is_dir():
            return []
        iterator = base.rglob("*") if recursive else base.iterdir()
        return sorted(str(p.relative_to(repo)).replace("\\", "/") for p in iterator if p.is_file())
    args = ["ls-tree", "--name-only"]
    if recursive:
        args.append("-r")
    args.extend([rev, f"{directory}/"])
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        return []
    return sorted(line.strip() for line in result.stdout.splitlines() if line.strip())


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _norm_rel_path(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    if cleaned in ("", ".", "./"):
        return "."
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/") or "."


def parse_workspace_paths(pyproject_text: str | None) -> set[str]:
    paths = {"."}
    if not pyproject_text:
        return paths
    try:
        data = tomllib.loads(pyproject_text)
    except tomllib.TOMLDecodeError:
        return paths
    members = data.get("tool", {}).get("uv", {}).get("workspace", {}).get("members", [])
    if isinstance(members, list):
        for item in members:
            if isinstance(item, str):
                paths.add(_norm_rel_path(item))
    return paths


# ─── Lockfile parsers ────────────────────────────────────────────────


def parse_uv_lock(
    text: str | None,
    *,
    workspace_paths: set[str] | None = None,
) -> dict[str, Package]:
    """Parse uv.lock preserving every variant of a package (e.g. per-platform)."""
    if not text:
        return {}
    allowed_local = workspace_paths if workspace_paths is not None else {"."}
    packages: dict[str, Package] = {}
    data = tomllib.loads(text)
    seen_counts: dict[str, int] = {}

    for entry in data.get("package", []):
        name = str(entry["name"])
        version = str(entry.get("version", ""))
        source = entry.get("source", {})
        local_path: str | None = None
        for local_key in ("editable", "virtual", "directory"):
            if local_key in source and isinstance(source[local_key], str):
                local_path = _norm_rel_path(source[local_key])
                break

        is_local = local_path is not None and local_path in allowed_local
        if "registry" in source:
            origin = f"registry {source['registry']}"
        elif is_local:
            origin = "local"
        elif local_path is not None:
            origin = f"local-untrusted {local_path}"
        else:
            origin = json.dumps(source, sort_keys=True)

        raw_artifacts: list[dict[str, Any]] = []
        if "sdist" in entry and isinstance(entry["sdist"], dict):
            raw_artifacts.append(entry["sdist"])
        raw_artifacts.extend(w for w in entry.get("wheels", []) if isinstance(w, dict))

        artifacts: list[Artifact] = []
        for art in raw_artifacts:
            url = str(art.get("url", ""))
            digest = str(art.get("hash", ""))
            filename = Path(urllib.parse.urlsplit(url).path).name if url else ""
            upload_time = _parse_iso_datetime(art.get("upload-time"))
            artifacts.append(
                Artifact(url=url, digest=digest, filename=filename, upload_time=upload_time)
            )
        artifacts.sort(key=lambda a: (a.url, a.filename, a.digest))

        base_key = f"{name.lower()}=={version}@{origin}"
        idx = seen_counts.get(base_key, 0)
        seen_counts[base_key] = idx + 1
        key = base_key if idx == 0 else f"{base_key}#{idx}"

        packages[key] = Package(
            key=key,
            ecosystem="PyPI",
            name=name,
            version=version,
            origin=origin,
            artifacts=tuple(artifacts),
            local=is_local,
        )
    return packages


def parse_npm_lock(text: str | None) -> tuple[dict[str, Package], list[Finding]]:
    """Parse npm lockfile v2/v3; fail closed on unsupported lockfile versions."""
    if text is None:
        return {}, []
    findings: list[Finding] = []
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return {}, [Finding(BLOCK, "invalid npm lockfile", "frontend/package-lock.json", str(exc))]
    if not isinstance(data, dict):
        return {}, [
            Finding(
                BLOCK,
                "invalid npm lockfile",
                "frontend/package-lock.json",
                "root JSON value is not an object",
            )
        ]

    lock_version = data.get("lockfileVersion")
    raw_packages = data.get("packages")
    if lock_version not in (2, 3) or not isinstance(raw_packages, dict):
        return {}, [
            Finding(
                BLOCK,
                "unsupported npm lockfile format",
                "frontend/package-lock.json",
                f"expected lockfileVersion 2 or 3 with 'packages' map, got {lock_version!r}",
            )
        ]

    packages: dict[str, Package] = {}
    for key, entry in raw_packages.items():
        if not key:
            continue
        if not isinstance(entry, dict):
            findings.append(
                Finding(
                    BLOCK,
                    "invalid npm lock entry",
                    "frontend/package-lock.json",
                    f"entry {key!r} is not an object",
                )
            )
            continue
        name = str(entry.get("name") or key.rsplit("node_modules/", 1)[-1])
        version = str(entry.get("version", ""))
        resolved = str(entry.get("resolved", ""))
        if entry.get("link") is True:
            findings.append(
                Finding(
                    BLOCK,
                    "unexpected npm link package",
                    "frontend/package-lock.json",
                    f"{key} uses link: true (target: {resolved or '(missing)'}); "
                    "frontend has no npm workspaces",
                )
            )
            continue
        resolved_missing = not resolved
        if resolved_missing:
            origin = "missing-resolved"
        elif resolved.startswith(NPM_REGISTRY):
            origin = f"registry {NPM_REGISTRY}"
        else:
            origin = f"url {resolved}"
        integrity = str(entry.get("integrity", ""))
        filename = Path(urllib.parse.urlsplit(resolved).path).name if resolved else ""
        artifacts = (Artifact(url=resolved, digest=integrity, filename=filename),)
        packages[key] = Package(
            key=key,
            ecosystem="npm",
            name=name,
            version=version,
            origin=origin,
            artifacts=artifacts,
            has_install_script=bool(entry.get("hasInstallScript")),
            local=False,
            resolved_missing=resolved_missing,
        )
    return packages, findings


# ─── Indentation-aware YAML helpers ──────────────────────────────────


def _strip_yaml_comment(value: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(value):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif (
            ch == "#" and not in_single and not in_double and (idx == 0 or value[idx - 1].isspace())
        ):
            return value[:idx].rstrip()
    return value.strip()


def _unquote_yaml_scalar(value: str) -> str:
    val = _strip_yaml_comment(value)
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def _iter_yaml_entries(text: str) -> Iterable[tuple[int, tuple[str, ...], str, str]]:
    """Yield (line_no, key_path, key, raw_value) skipping block scalars (e.g. run: |).

    Handles nested mappings, list-item mappings (`- key: val`) and skips lines
    inside literal/folded block scalars so shell scripts cannot spoof YAML keys.
    """
    stack: list[tuple[int, str]] = []
    block_indent: int | None = None

    for line_no, raw_line in enumerate(text.splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))

        if block_indent is not None:
            if indent > block_indent:
                continue
            block_indent = None

        if stripped.startswith("#"):
            continue

        # Handle sequence prefix `- ` while preserving the effective key column.
        work = stripped
        eff_indent = indent
        while work.startswith("- ") or work == "-":
            if work == "-":
                work = ""
                break
            after = work[2:]
            lead = len(after) - len(after.lstrip(" "))
            eff_indent += 2 + lead
            work = after.lstrip(" ")
        if not work or work.startswith("#"):
            continue

        # Pop mapping levels at or deeper than current effective indentation.
        while stack and stack[-1][0] >= eff_indent:
            stack.pop()

        # Flow mapping inline (e.g. `- { uses: actions/checkout@v4 }`)
        if work.startswith("{"):
            path = tuple(k for _, k in stack)
            yield line_no, path, "__flow__", work
            continue

        # Split mapping key: value (ignore colons inside quotes or URLs without space).
        colon_idx = -1
        in_s = False
        in_d = False
        for i, ch in enumerate(work):
            if ch == "'" and not in_d:
                in_s = not in_s
            elif ch == '"' and not in_s:
                in_d = not in_d
            elif (
                ch == ":"
                and not in_s
                and not in_d
                and (i + 1 == len(work) or work[i + 1].isspace())
            ):
                colon_idx = i
                break
        if colon_idx <= 0:
            continue

        key = _unquote_yaml_scalar(work[:colon_idx])
        val = work[colon_idx + 1 :].strip()
        val_no_comment = _strip_yaml_comment(val)

        path = (*(k for _, k in stack), key)
        if BLOCK_SCALAR_RE.match(val_no_comment):
            block_indent = eff_indent
            stack.append((eff_indent, key))
            continue

        yield line_no, path, key, val_no_comment
        if not val_no_comment:
            stack.append((eff_indent, key))


def parse_zizmor_unpinned_allowlist(text: str | None) -> list[str]:
    """Read ONLY `rules.unpinned-uses.config.policies` entries with value `any`."""
    if not text:
        return []
    allowed: list[str] = []
    target_prefix = ("rules", "unpinned-uses", "config", "policies")
    for _, path, key, val in _iter_yaml_entries(text):
        if (
            len(path) == len(target_prefix) + 1
            and path[:-1] == target_prefix
            and _unquote_yaml_scalar(val) == "any"
        ):
            allowed.append(key)
    return allowed


def _matches_zizmor_policy(action_name: str, pattern: str) -> bool:
    """Match zizmor unpinned-uses policy keys (exact action or owner/* prefix)."""
    action_lower = action_name.lower()
    pat_lower = pattern.lower()
    if pat_lower == "*":
        return True
    if pat_lower.endswith("/*"):
        prefix = pat_lower[:-1]  # keeps trailing slash
        return action_lower.startswith(prefix)
    return action_lower == pat_lower


def parse_workflow_refs(
    path: str,
    text: str,
) -> tuple[list[ActionRef], list[DockerImageRef], list[str]]:
    """Extract GitHub Action `uses:` refs, container images, and local action paths."""
    actions: list[ActionRef] = []
    images: list[DockerImageRef] = []
    local_actions: list[str] = []

    for line_no, path_keys, key, val in _iter_yaml_entries(text):
        if key == "__flow__":
            for match in FLOW_USES_RE.finditer(val):
                raw = next(g for g in match.groups() if g is not None)
                _record_uses(path, line_no, raw, actions, images, local_actions)
            for match in FLOW_IMAGE_RE.finditer(val):
                raw = next(g for g in match.groups() if g is not None)
                images.append(DockerImageRef(file=path, line=line_no, image=raw))
            continue

        if key == "uses" and val:
            raw = _unquote_yaml_scalar(val)
            _record_uses(path, line_no, raw, actions, images, local_actions)
        elif key == "image" and val:
            raw = _unquote_yaml_scalar(val)
            if raw.startswith("docker://"):
                images.append(
                    DockerImageRef(file=path, line=line_no, image=raw[len("docker://") :])
                )
            elif any(seg in path_keys for seg in ("container", "services", "runs")):
                images.append(DockerImageRef(file=path, line=line_no, image=raw))
        elif key == "container" and val:
            if "{" in val:
                for match in FLOW_IMAGE_RE.finditer(val):
                    raw = next(g for g in match.groups() if g is not None)
                    images.append(DockerImageRef(file=path, line=line_no, image=raw))
            else:
                raw = _unquote_yaml_scalar(val)
                if raw:
                    images.append(DockerImageRef(file=path, line=line_no, image=raw))
        elif val and "{" in val and ("services" in path_keys or key == "services"):
            for match in FLOW_IMAGE_RE.finditer(val):
                raw = next(g for g in match.groups() if g is not None)
                images.append(DockerImageRef(file=path, line=line_no, image=raw))

    return actions, images, local_actions


def _record_uses(
    workflow: str,
    line: int,
    raw: str,
    actions: list[ActionRef],
    images: list[DockerImageRef],
    local_actions: list[str],
) -> None:
    if raw.startswith("./"):
        local_actions.append(_norm_rel_path(raw))
        return
    if raw.startswith("docker://"):
        images.append(DockerImageRef(file=workflow, line=line, image=raw[len("docker://") :]))
        return
    if "@" not in raw:
        actions.append(ActionRef(workflow=workflow, line=line, raw=raw, repo=raw, ref=""))
        return
    action_path, ref = raw.rsplit("@", 1)
    parts = action_path.split("/")
    repo = "/".join(parts[:2]) if len(parts) >= 2 else action_path
    actions.append(ActionRef(workflow=workflow, line=line, raw=raw, repo=repo, ref=ref))


def parse_docker_compose_images(path: str, text: str) -> list[DockerImageRef]:
    """Extract `services.<name>.image` entries from a docker-compose YAML file."""
    images: list[DockerImageRef] = []
    for line_no, path_keys, key, val in _iter_yaml_entries(text):
        if key == "__flow__" and "services" in path_keys:
            for match in FLOW_IMAGE_RE.finditer(val):
                raw = next(g for g in match.groups() if g is not None)
                images.append(DockerImageRef(file=path, line=line_no, image=raw))
        elif key == "image" and val and "services" in path_keys:
            images.append(DockerImageRef(file=path, line=line_no, image=_unquote_yaml_scalar(val)))
    return images


# ─── Waivers ─────────────────────────────────────────────────────────


def parse_waivers_text(
    text: str | None,
    source_label: str,
    today: date,
) -> tuple[dict[tuple[str, str, str, str], Waiver], list[Finding]]:
    """Parse and strictly validate time-bounded advisory waivers."""
    if text is None:
        return {}, []
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return {}, [Finding(BLOCK, "invalid waivers file", source_label, str(exc))]

    active: dict[tuple[str, str, str, str], Waiver] = {}
    findings: list[Finding] = []
    seen_keys: set[tuple[str, str, str, str]] = set()

    for idx, entry in enumerate(data.get("waiver", []), 1):
        if not isinstance(entry, dict):
            findings.append(
                Finding(BLOCK, "invalid waiver", source_label, f"entry #{idx} is not a table")
            )
            continue
        missing = [
            f
            for f in ("id", "ecosystem", "package", "version", "expires", "reason")
            if not str(entry.get(f, "")).strip()
        ]
        if missing:
            findings.append(
                Finding(
                    BLOCK,
                    "invalid waiver",
                    source_label,
                    f"entry #{idx} missing required fields: {', '.join(missing)}",
                )
            )
            continue

        advisory_id = str(entry["id"]).strip()
        ecosystem = str(entry["ecosystem"]).strip()
        package = str(entry["package"]).strip().lower()
        version = str(entry["version"]).strip()
        reason = str(entry["reason"]).strip()

        if advisory_id.startswith("MAL-"):
            findings.append(
                Finding(
                    BLOCK,
                    "malicious package waiver forbidden",
                    source_label,
                    f"{advisory_id} for {package} cannot be waived",
                )
            )
            continue

        if ecosystem not in ("PyPI", "npm"):
            findings.append(
                Finding(
                    BLOCK,
                    "invalid waiver",
                    source_label,
                    f"entry #{idx} unsupported ecosystem {ecosystem!r}",
                )
            )
            continue

        try:
            expires = date.fromisoformat(str(entry["expires"]).strip())
        except ValueError:
            findings.append(
                Finding(
                    BLOCK,
                    "invalid waiver",
                    source_label,
                    f"entry #{idx} invalid expires date {entry['expires']!r}",
                )
            )
            continue

        key = (advisory_id, ecosystem, package, version)
        if key in seen_keys:
            findings.append(
                Finding(
                    BLOCK,
                    "duplicate waiver",
                    source_label,
                    f"duplicate waiver for {advisory_id} on {ecosystem} {package} {version}",
                )
            )
            continue
        seen_keys.add(key)

        waiver = Waiver(
            advisory_id=advisory_id,
            ecosystem=ecosystem,
            package=package,
            version=version,
            expires=expires,
            reason=reason,
        )
        if expires < today:
            findings.append(
                Finding(
                    REVIEW,
                    "expired waiver",
                    source_label,
                    f"{advisory_id} for {ecosystem} {package} {version} expired on {expires.isoformat()}",
                )
            )
        else:
            active[key] = waiver
    return active, findings


# ─── Offline / structural checks ─────────────────────────────────────


def _strip_npmrc_inline_comment(value: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(value):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif (
            ch in ("#", ";")
            and not in_single
            and not in_double
            and (idx == 0 or value[idx - 1].isspace())
        ):
            return value[:idx].rstrip()
    return value.strip()


def _effective_npmrc_ignore_scripts(npmrc_text: str | None) -> bool:
    """Evaluate effective ignore-scripts setting (last non-comment assignment wins)."""
    if not npmrc_text:
        return False
    effective = False
    for raw_line in npmrc_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")) or "=" not in line:
            continue
        key, val = line.split("=", 1)
        if key.strip().lower() == "ignore-scripts":
            val_clean = _strip_npmrc_inline_comment(val).strip("'\"").lower()
            effective = val_clean in ("true", "1")
    return effective


def _npm_resolved_matches_identity(pkg: Package, url: str) -> bool:
    """Verify npm tarball URL points to the claimed package and version on registry.npmjs.org."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != "registry.npmjs.org":
        return False
    path = urllib.parse.unquote(parsed.path)
    # Standard registry paths:
    #   /pkg/-/pkg-1.2.3.tgz
    #   /@scope/pkg/-/pkg-1.2.3.tgz
    short_name = (
        pkg.name.split("/", 1)[1] if pkg.name.startswith("@") and "/" in pkg.name else pkg.name
    )
    expected_prefix = f"/{pkg.name}/-/"
    expected_file = f"{short_name}-{pkg.version}.tgz"
    return path == expected_prefix + expected_file


def check_lockfile_integrity(
    pypi_pkgs: dict[str, Package],
    npm_pkgs: dict[str, Package],
    npmrc_text: str | None,
    *,
    has_npm_shrinkwrap: bool = False,
) -> list[Finding]:
    findings: list[Finding] = []
    if has_npm_shrinkwrap:
        findings.append(
            Finding(
                BLOCK,
                "unexpected npm-shrinkwrap.json",
                "frontend/npm-shrinkwrap.json",
                "npm prefers npm-shrinkwrap.json over package-lock.json; remove it",
            )
        )

    for pkg in pypi_pkgs.values():
        if pkg.local:
            continue
        if pkg.origin != f"registry {PYPI_REGISTRY}":
            findings.append(
                Finding(
                    BLOCK,
                    "foreign package source",
                    "uv.lock",
                    f"{pkg.name} {pkg.version}: {pkg.origin}",
                )
            )
        if not pkg.artifacts:
            findings.append(
                Finding(BLOCK, "missing package artifacts", "uv.lock", f"{pkg.name} {pkg.version}")
            )
        for art in pkg.artifacts:
            parsed = urllib.parse.urlsplit(art.url)
            if parsed.scheme != "https" or parsed.hostname != PYPI_FILES_HOST:
                findings.append(
                    Finding(
                        BLOCK,
                        "foreign artifact url",
                        "uv.lock",
                        f"{pkg.name} {pkg.version}: {art.url or '(missing)'}",
                    )
                )
            if not SHA256_HASH_RE.match(art.digest):
                findings.append(
                    Finding(
                        BLOCK,
                        "invalid package hash",
                        "uv.lock",
                        f"{pkg.name} {pkg.version} ({art.filename}): {art.digest or '(missing)'}",
                    )
                )

    for pkg in npm_pkgs.values():
        if pkg.local:
            continue
        if pkg.resolved_missing:
            findings.append(
                Finding(
                    BLOCK,
                    "missing resolved url",
                    "frontend/package-lock.json",
                    f"{pkg.name} {pkg.version} has no resolved registry URL",
                )
            )
            continue
        for art in pkg.artifacts:
            if not _npm_resolved_matches_identity(pkg, art.url):
                findings.append(
                    Finding(
                        BLOCK,
                        "foreign or mismatched npm tarball",
                        "frontend/package-lock.json",
                        f"{pkg.name} {pkg.version}: {art.url}",
                    )
                )
            if not SRI_HASH_RE.match(art.digest):
                findings.append(
                    Finding(
                        BLOCK,
                        "invalid package hash",
                        "frontend/package-lock.json",
                        f"{pkg.name} {pkg.version}: {art.digest or '(missing)'}",
                    )
                )

    if npm_pkgs and not _effective_npmrc_ignore_scripts(npmrc_text):
        findings.append(
            Finding(
                REVIEW,
                "npm scripts allowed",
                "frontend/.npmrc",
                "effective ignore-scripts is not true; local npm installs can run lifecycle scripts",
            )
        )
    return findings


def check_workflow_pins(actions: Iterable[ActionRef], allowlist: list[str]) -> list[Finding]:
    findings: list[Finding] = []
    for act in actions:
        if SHA40_RE.match(act.ref):
            continue
        action_name = act.raw.rsplit("@", 1)[0] if "@" in act.raw else act.raw
        if any(_matches_zizmor_policy(action_name, pattern) for pattern in allowlist):
            continue
        findings.append(
            Finding(
                BLOCK,
                "unpinned github action",
                f"{act.workflow}:{act.line}",
                f"{act.raw} is not pinned to a 40-character commit SHA",
            )
        )
    return findings


def check_docker_images(images: Iterable[DockerImageRef]) -> list[Finding]:
    findings: list[Finding] = []
    for ref in images:
        if DIGEST_RE.search(ref.image):
            continue
        name_part = ref.image.split("@", 1)[0]
        last_segment = name_part.rsplit("/", 1)[-1]
        tag = last_segment.split(":", 1)[1] if ":" in last_segment else ""
        if not tag or tag.lower() in FLOATING_TAGS:
            findings.append(
                Finding(
                    BLOCK,
                    "unpinned container image",
                    f"{ref.file}:{ref.line}",
                    f"{ref.image} uses a floating tag with no @sha256 digest",
                )
            )
        else:
            findings.append(
                Finding(
                    REVIEW,
                    "container image without digest",
                    f"{ref.file}:{ref.line}",
                    f"{ref.image} has no @sha256 digest pin",
                )
            )
    return findings


def diff_packages(
    base_pkgs: dict[str, Package],
    head_pkgs: dict[str, Package],
    lock_path: str,
) -> tuple[list[Finding], list[tuple[Package | None, Package]]]:
    """Compare lockfiles; return (findings, [(old_pkg_or_none, new_pkg)])."""
    findings: list[Finding] = []
    changed: list[tuple[Package | None, Package]] = []

    base_by_name: dict[str, list[Package]] = {}
    for pkg in base_pkgs.values():
        if not pkg.local:
            base_by_name.setdefault(pkg.name.lower(), []).append(pkg)

    for key, new in head_pkgs.items():
        if new.local:
            continue
        old = base_pkgs.get(key)
        if old is None:
            # Look for a previous version of the same package name (for bump/provenance checks).
            prev_candidates = base_by_name.get(new.name.lower(), [])
            prev = prev_candidates[0] if len(prev_candidates) == 1 else None
            changed.append((prev, new))
            if new.has_install_script and (prev is None or not prev.has_install_script):
                rule = "npm install script" if prev is None else "npm install script added"
                findings.append(
                    Finding(
                        REVIEW,
                        rule,
                        lock_path,
                        f"{new.name} {new.version} declares hasInstallScript",
                    )
                )
            continue

        if new.has_install_script and not old.has_install_script:
            findings.append(
                Finding(
                    REVIEW,
                    "npm install script added",
                    lock_path,
                    f"{new.name} {new.version} added hasInstallScript",
                )
            )

        if old.version != new.version:
            changed.append((old, new))
            continue

        # Same version: check artifact URL-to-digest bindings individually.
        old_map = {a.url: a.digest for a in old.artifacts}
        new_map = {a.url: a.digest for a in new.artifacts}
        tampered = [u for u, d in new_map.items() if u in old_map and old_map[u] != d]
        added_urls = [u for u in new_map if u not in old_map]
        if tampered:
            findings.append(
                Finding(
                    BLOCK,
                    "lock hash changed without version bump",
                    lock_path,
                    f"{new.name} {new.version}: {len(tampered)} artifact digest(s) changed",
                )
            )
        elif added_urls:
            findings.append(
                Finding(
                    REVIEW,
                    "artifact added without version bump",
                    lock_path,
                    f"{new.name} {new.version}: {len(added_urls)} new artifact(s)",
                )
            )
            changed.append((old, new))

    return findings, changed


# ─── Online HTTP helpers ─────────────────────────────────────────────


def _http_json(
    url: str,
    *,
    payload: object | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    req_headers = {"User-Agent": "ha-nanit-dep-audit"}
    if headers:
        req_headers.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers)
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_status(url: str) -> int:
    req = urllib.request.Request(url, headers={"User-Agent": "ha-nanit-dep-audit"}, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


# ─── Online checks ───────────────────────────────────────────────────


def check_osv(
    packages: list[Package],
    waivers: dict[tuple[str, str, str, str], Waiver],
) -> tuple[list[Finding], bool]:
    """Query OSV batch API with strict result-length verification and pagination."""
    unique: list[Package] = []
    seen: set[tuple[str, str, str]] = set()
    for pkg in packages:
        if pkg.local or not pkg.version:
            continue
        ident = (pkg.ecosystem, pkg.name.lower(), pkg.version)
        if ident not in seen:
            seen.add(ident)
            unique.append(pkg)
    if not unique:
        return [], False

    findings: list[Finding] = []
    incomplete = False
    collected: dict[tuple[str, str, str], list[str]] = {}
    pending: list[tuple[Package, str | None]] = [(pkg, None) for pkg in unique]

    for _ in range(OSV_MAX_PAGES):
        if not pending:
            break
        next_pending: list[tuple[Package, str | None]] = []
        for i in range(0, len(pending), OSV_BATCH_SIZE):
            batch = pending[i : i + OSV_BATCH_SIZE]
            queries: list[dict[str, Any]] = []
            for pkg, token in batch:
                q: dict[str, Any] = {
                    "package": {"ecosystem": pkg.ecosystem, "name": pkg.name},
                    "version": pkg.version,
                }
                if token:
                    q["page_token"] = token
                queries.append(q)
            try:
                resp = _http_json(OSV_BATCH_URL, payload={"queries": queries})
            except (OSError, ValueError, http.client.HTTPException) as exc:
                findings.append(
                    Finding(REVIEW, "osv unreachable", "osv.dev", f"batch query failed: {exc}")
                )
                return findings, True

            if not isinstance(resp, dict) or not isinstance(resp.get("results"), list):
                findings.append(
                    Finding(
                        REVIEW,
                        "osv incomplete response",
                        "osv.dev",
                        "response missing valid 'results' list",
                    )
                )
                return findings, True

            results = resp["results"]
            if len(results) != len(batch):
                findings.append(
                    Finding(
                        REVIEW,
                        "osv incomplete response",
                        "osv.dev",
                        f"expected {len(batch)} results, got {len(results)}",
                    )
                )
                return findings, True

            for (pkg, _), result in zip(batch, results, strict=True):
                if not isinstance(result, dict):
                    findings.append(
                        Finding(
                            REVIEW,
                            "osv incomplete response",
                            "osv.dev",
                            f"non-object result for {pkg.name} {pkg.version}",
                        )
                    )
                    return findings, True
                ident = (pkg.ecosystem, pkg.name.lower(), pkg.version)
                ids = collected.setdefault(ident, [])
                vulns = result.get("vulns")
                if vulns is not None:
                    if not isinstance(vulns, list):
                        findings.append(
                            Finding(
                                REVIEW,
                                "osv malformed response",
                                "osv.dev",
                                f"non-list 'vulns' for {pkg.name} {pkg.version}",
                            )
                        )
                        return findings, True
                    for vuln in vulns:
                        if (
                            not isinstance(vuln, dict)
                            or not isinstance(vuln.get("id"), str)
                            or not vuln["id"].strip()
                        ):
                            findings.append(
                                Finding(
                                    REVIEW,
                                    "osv malformed response",
                                    "osv.dev",
                                    f"malformed advisory entry for {pkg.name} {pkg.version}",
                                )
                            )
                            return findings, True
                        ids.append(vuln["id"].strip())
                if "next_page_token" in result and result["next_page_token"] is not None:
                    next_token = result["next_page_token"]
                    if not isinstance(next_token, str) or not next_token.strip():
                        findings.append(
                            Finding(
                                REVIEW,
                                "osv malformed response",
                                "osv.dev",
                                f"invalid next_page_token for {pkg.name} {pkg.version}",
                            )
                        )
                        return findings, True
                    next_pending.append((pkg, next_token))
        pending = next_pending

    if pending:
        incomplete = True
        findings.append(
            Finding(
                REVIEW,
                "osv pagination limit exceeded",
                "osv.dev",
                f"{len(pending)} package(s) still had unconsumed OSV pages",
            )
        )

    for pkg in unique:
        ident = (pkg.ecosystem, pkg.name.lower(), pkg.version)
        ids = sorted(set(collected.get(ident, [])))
        if not ids:
            continue
        malicious = [vid for vid in ids if vid.startswith("MAL-")]
        if malicious:
            findings.append(
                Finding(
                    BLOCK,
                    "malicious package",
                    "osv.dev",
                    f"{pkg.ecosystem} {pkg.name} {pkg.version}: {', '.join(malicious)}",
                )
            )
            continue
        unwaived = [
            vid for vid in ids if (vid, pkg.ecosystem, pkg.name.lower(), pkg.version) not in waivers
        ]
        if unwaived:
            findings.append(
                Finding(
                    BLOCK,
                    "known vulnerability",
                    "osv.dev",
                    f"{pkg.ecosystem} {pkg.name} {pkg.version}: {', '.join(unwaived[:5])}",
                )
            )
    return findings, incomplete


def _fetch_pypi_release(pkg: Package) -> tuple[Package, dict[str, Any] | None, str | None]:
    url = (
        f"https://pypi.org/pypi/{urllib.parse.quote(pkg.name)}/"
        f"{urllib.parse.quote(pkg.version)}/json"
    )
    try:
        data = _http_json(url)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return pkg, None, str(exc)
    return pkg, data if isinstance(data, dict) else None, None


def _pypi_artifact_has_provenance(name: str, version: str, filename: str) -> bool | None:
    """Check PyPI PEP 740 provenance at /integrity/<name>/<version>/<filename>/provenance."""
    url = (
        f"https://pypi.org/integrity/{urllib.parse.quote(name)}/"
        f"{urllib.parse.quote(version)}/{urllib.parse.quote(filename)}/provenance"
    )
    try:
        status = _http_status(url)
    except (OSError, http.client.HTTPException):
        return None
    if status == 200:
        return True
    if status == 404:
        return False
    return None


def _pypi_package_provenance(pkg: Package) -> tuple[bool | None, list[str]]:
    """Return (all_locked_artifacts_attested, missing_filenames)."""
    filenames = [a.filename for a in pkg.artifacts if a.filename]
    if not filenames:
        return None, []
    missing: list[str] = []
    any_true = False
    for fname in filenames:
        res = _pypi_artifact_has_provenance(pkg.name, pkg.version, fname)
        if res is None:
            return None, []
        if res:
            any_true = True
        else:
            missing.append(fname)
    if not missing and any_true:
        return True, []
    return False, missing


def check_pypi_metadata(
    packages: list[Package],
    *,
    verify_digests: bool = False,
) -> tuple[list[Finding], dict[str, dict[str, Any]], bool]:
    """Check PyPI yanked status and (optionally) artifact sha256 digests."""
    pypi = [p for p in packages if p.ecosystem == "PyPI" and not p.local and p.version]
    if not pypi:
        return [], {}, False
    findings: list[Finding] = []
    metadata: dict[str, dict[str, Any]] = {}
    incomplete = False

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        for pkg, data, err in pool.map(_fetch_pypi_release, pypi):
            if err or data is None:
                incomplete = True
                findings.append(
                    Finding(
                        REVIEW,
                        "pypi unreachable",
                        "pypi.org",
                        f"{pkg.name} {pkg.version}: {err}",
                    )
                )
                continue
            metadata[pkg.key] = data
            info = data.get("info", {})
            urls = data.get("urls", [])
            by_filename = {
                str(u.get("filename")): u for u in urls if isinstance(u, dict) and u.get("filename")
            }

            matched_yanked = [
                by_filename[a.filename]
                for a in pkg.artifacts
                if a.filename in by_filename and by_filename[a.filename].get("yanked")
            ]
            if (
                info.get("yanked")
                or matched_yanked
                or (urls and all(u.get("yanked") for u in urls))
            ):
                reason = info.get("yanked_reason") or next(
                    (u.get("yanked_reason") for u in matched_yanked if u.get("yanked_reason")),
                    next((u.get("yanked_reason") for u in urls if u.get("yanked_reason")), ""),
                )
                suffix = f" ({reason})" if reason else ""
                findings.append(
                    Finding(
                        BLOCK,
                        "yanked release",
                        "pypi.org",
                        f"{pkg.name} {pkg.version} is yanked on PyPI{suffix}",
                    )
                )

            if verify_digests:
                for art in pkg.artifacts:
                    meta = by_filename.get(art.filename)
                    if meta is None:
                        findings.append(
                            Finding(
                                BLOCK,
                                "artifact missing on pypi",
                                "uv.lock",
                                f"{pkg.name} {pkg.version}: {art.filename} not in PyPI release metadata",
                            )
                        )
                        continue
                    meta_url = meta.get("url")
                    meta_sha = (
                        meta.get("digests", {}).get("sha256")
                        if isinstance(meta.get("digests"), dict)
                        else None
                    )
                    if (
                        not isinstance(meta_url, str)
                        or not meta_url
                        or not isinstance(meta_sha, str)
                        or not meta_sha
                    ):
                        incomplete = True
                        findings.append(
                            Finding(
                                REVIEW,
                                "missing pypi artifact metadata",
                                "pypi.org",
                                f"{pkg.name} {pkg.version} ({art.filename}) lacks authoritative url/sha256",
                            )
                        )
                        continue
                    if meta_url != art.url:
                        findings.append(
                            Finding(
                                BLOCK,
                                "artifact url mismatch",
                                "uv.lock",
                                f"{pkg.name} {pkg.version} ({art.filename}) URL does not match PyPI",
                            )
                        )
                    if f"sha256:{meta_sha}" != art.digest:
                        findings.append(
                            Finding(
                                BLOCK,
                                "artifact digest mismatch",
                                "uv.lock",
                                f"{pkg.name} {pkg.version} ({art.filename}) digest does not match PyPI",
                            )
                        )

    return findings, metadata, incomplete


def check_changed_release_signals(
    changed: list[tuple[Package | None, Package]],
    *,
    min_age_days: int,
    now: datetime,
    online: bool,
    pypi_metadata: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[Finding], bool]:
    """Check release age, deprecation and provenance regression for added/bumped packages."""
    findings: list[Finding] = []
    incomplete = False
    cutoff = now - timedelta(days=min_age_days)
    pypi_meta_map = pypi_metadata or {}

    for old, new in changed:
        if new.ecosystem == "PyPI":
            upload_time: datetime | None = None if online else new.upload_time
            if online:
                data = pypi_meta_map.get(new.key)
                if data is None:
                    _, data, err = _fetch_pypi_release(new)
                    if err:
                        incomplete = True
                if data:
                    by_file = {
                        str(u.get("filename")): u
                        for u in data.get("urls", [])
                        if isinstance(u, dict) and u.get("filename")
                    }
                    authoritative_times = [
                        dt
                        for a in new.artifacts
                        if a.filename in by_file
                        and (
                            dt := _parse_iso_datetime(
                                by_file[a.filename].get("upload_time_iso_8601")
                            )
                        )
                        is not None
                    ]
                    if new.artifacts and len(authoritative_times) == len(new.artifacts):
                        upload_time = max(authoritative_times)
            if upload_time is not None and upload_time > cutoff:
                age_days = max(0, (now - upload_time).days)
                findings.append(
                    Finding(
                        REVIEW,
                        "young release",
                        "uv.lock",
                        f"{new.name} {new.version} uploaded {upload_time:%Y-%m-%d} "
                        f"({age_days}d old, minimum {min_age_days}d)",
                    )
                )
            elif online and upload_time is None:
                incomplete = True
                findings.append(
                    Finding(
                        REVIEW,
                        "missing release timestamp",
                        "pypi.org",
                        f"{new.name} {new.version}: could not verify authoritative upload time",
                    )
                )

            if online and old is not None and old.artifacts and new.artifacts:
                old_prov, _ = _pypi_package_provenance(old)
                new_prov, missing = _pypi_package_provenance(new)
                if old_prov is None or new_prov is None:
                    incomplete = True
                    findings.append(
                        Finding(
                            REVIEW,
                            "provenance check incomplete",
                            "pypi.org",
                            f"{new.name} {old.version} -> {new.version}: could not verify PEP 740 provenance",
                        )
                    )
                elif old_prov is True and new_prov is False:
                    findings.append(
                        Finding(
                            REVIEW,
                            "provenance dropped",
                            "pypi.org",
                            f"{new.name} {old.version} had PEP 740 provenance, "
                            f"{new.version} missing on {len(missing)} artifact(s)",
                        )
                    )
        elif new.ecosystem == "npm" and online:
            url = f"https://registry.npmjs.org/{urllib.parse.quote(new.name, safe='@/')}"
            try:
                data = _http_json(url)
            except (OSError, ValueError, http.client.HTTPException) as exc:
                incomplete = True
                findings.append(
                    Finding(REVIEW, "npm unreachable", "registry.npmjs.org", f"{new.name}: {exc}")
                )
                continue
            if not isinstance(data, dict):
                incomplete = True
                continue
            time_map = data.get("time", {})
            published = _parse_iso_datetime(time_map.get(new.version))
            if published is not None and published > cutoff:
                age_days = max(0, (now - published).days)
                findings.append(
                    Finding(
                        REVIEW,
                        "young release",
                        "frontend/package-lock.json",
                        f"{new.name} {new.version} published {published:%Y-%m-%d} "
                        f"({age_days}d old, minimum {min_age_days}d)",
                    )
                )
            elif published is None:
                incomplete = True
                findings.append(
                    Finding(
                        REVIEW,
                        "missing release timestamp",
                        "registry.npmjs.org",
                        f"{new.name} {new.version}: could not verify publish time",
                    )
                )

            versions = data.get("versions", {})
            new_meta = versions.get(new.version, {})
            if isinstance(new_meta, dict):
                if new_meta.get("deprecated"):
                    findings.append(
                        Finding(
                            REVIEW,
                            "deprecated release",
                            "registry.npmjs.org",
                            f"{new.name} {new.version}: {new_meta['deprecated']}",
                        )
                    )
                dist = new_meta.get("dist")
                expected_url = dist.get("tarball") if isinstance(dist, dict) else None
                expected_int = dist.get("integrity") if isinstance(dist, dict) else None
                if (
                    not isinstance(expected_url, str)
                    or not expected_url
                    or not isinstance(expected_int, str)
                    or not expected_int
                ):
                    incomplete = True
                    findings.append(
                        Finding(
                            REVIEW,
                            "missing npm registry digest",
                            "registry.npmjs.org",
                            f"{new.name} {new.version} lacks authoritative dist.tarball/dist.integrity",
                        )
                    )
                else:
                    for art in new.artifacts:
                        if art.url != expected_url:
                            findings.append(
                                Finding(
                                    BLOCK,
                                    "artifact url mismatch",
                                    "frontend/package-lock.json",
                                    f"{new.name} {new.version} resolved URL does not match npm registry",
                                )
                            )
                        if art.digest != expected_int:
                            findings.append(
                                Finding(
                                    BLOCK,
                                    "artifact digest mismatch",
                                    "frontend/package-lock.json",
                                    f"{new.name} {new.version} integrity does not match npm registry",
                                )
                            )
            if old is not None:
                old_meta = versions.get(old.version, {})
                old_att = isinstance(old_meta, dict) and bool(
                    old_meta.get("dist", {}).get("attestations")
                )
                new_att = isinstance(new_meta, dict) and bool(
                    new_meta.get("dist", {}).get("attestations")
                )
                if old_att and not new_att:
                    findings.append(
                        Finding(
                            REVIEW,
                            "provenance dropped",
                            "registry.npmjs.org",
                            f"{new.name} {old.version} had npm provenance, {new.version} does not",
                        )
                    )
    return findings, incomplete


def check_changed_action_age(
    base_actions: list[ActionRef],
    head_actions: list[ActionRef],
    *,
    min_age_days: int,
    now: datetime,
) -> list[Finding]:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        return []
    base_pins = {(a.repo, a.ref) for a in base_actions}
    changed = [
        a for a in head_actions if SHA40_RE.match(a.ref) and (a.repo, a.ref) not in base_pins
    ]
    if not changed:
        return []
    cutoff = now - timedelta(days=min_age_days)
    findings: list[Finding] = []
    seen: set[tuple[str, str]] = set()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    for act in changed:
        pair = (act.repo, act.ref)
        if pair in seen:
            continue
        seen.add(pair)
        url = f"https://api.github.com/repos/{act.repo}/commits/{act.ref}"
        try:
            data = _http_json(url, headers=headers)
        except (OSError, ValueError, http.client.HTTPException):
            continue
        committed = _parse_iso_datetime(
            data.get("commit", {}).get("committer", {}).get("date")
            if isinstance(data, dict)
            else None
        )
        if committed is not None and committed > cutoff:
            age_days = max(0, (now - committed).days)
            findings.append(
                Finding(
                    REVIEW,
                    "young github action",
                    f"{act.workflow}:{act.line}",
                    f"{act.raw} committed {committed:%Y-%m-%d} "
                    f"({age_days}d old, minimum {min_age_days}d)",
                )
            )
    return findings


# ─── Orchestration & reporting ───────────────────────────────────────


def _collect_workflow_and_docker_refs(
    repo: Path,
    rev: str | None,
) -> tuple[list[ActionRef], list[DockerImageRef]]:
    actions: list[ActionRef] = []
    docker_images: list[DockerImageRef] = []
    pending_local: list[str] = []
    visited_files: set[str] = set()

    def scan_file(rel_path: str) -> None:
        if rel_path in visited_files:
            return
        text = _read_tree_file(repo, rev, rel_path)
        if not text:
            return
        visited_files.add(rel_path)
        wf_actions, wf_images, local_refs = parse_workflow_refs(rel_path, text)
        actions.extend(wf_actions)
        docker_images.extend(wf_images)
        pending_local.extend(local_refs)

    for wf in _list_tree_files(repo, rev, ".github/workflows"):
        if wf.endswith((".yml", ".yaml")):
            scan_file(wf)

    for act_file in _list_tree_files(repo, rev, ".github/actions", recursive=True):
        if Path(act_file).name in ("action.yml", "action.yaml"):
            scan_file(act_file)

    # Resolve any local composite/docker actions referenced by workflows or
    # nested local actions (e.g. `uses: ./tools/my-action`), rejecting traversal.
    while pending_local:
        local_ref = pending_local.pop(0)
        parts = Path(local_ref).parts
        if not parts or ".." in parts or Path(local_ref).is_absolute():
            continue
        if local_ref.endswith((".yml", ".yaml")):
            scan_file(local_ref)
        else:
            for candidate in (f"{local_ref}/action.yml", f"{local_ref}/action.yaml"):
                scan_file(candidate)

    for dev_file in _list_tree_files(repo, rev, "dev"):
        if "docker-compose" in Path(dev_file).name and dev_file.endswith((".yml", ".yaml")):
            text = _read_tree_file(repo, rev, dev_file)
            if text:
                docker_images.extend(parse_docker_compose_images(dev_file, text))

    return actions, docker_images


def run_audit(
    repo: Path,
    *,
    online: bool,
    diff_base: str | None = None,
    head_rev: str | None = None,
    min_age_days: int = DEFAULT_MIN_AGE_DAYS,
    waivers_rel_path: str = ".github/dep-audit-waivers.toml",
    waivers_path: Path | None = None,
    now: datetime | None = None,
) -> AuditSummary:
    current_time = now or datetime.now(UTC)
    findings: list[Finding] = []
    incomplete = False

    rev = head_rev if diff_base is not None else None
    merge_base = (
        _git(repo, "merge-base", diff_base, head_rev or "HEAD").strip()
        if diff_base is not None
        else None
    )

    # In --diff mode, active waivers MUST come from the trusted base branch so
    # a PR cannot waive an advisory it introduces. Proposed edits to the waiver
    # file are validated separately and trigger a full OSV check.
    waivers_changed = False
    proposed_waivers: dict[tuple[str, str, str, str], Waiver] = {}
    if waivers_path is not None:
        raw_waivers = waivers_path.read_text(encoding="utf-8") if waivers_path.is_file() else None
        active_waivers, waiver_findings = parse_waivers_text(
            raw_waivers, str(waivers_path), current_time.date()
        )
        findings.extend(waiver_findings)
    elif merge_base is not None:
        base_waivers_text = _read_tree_file(repo, merge_base, waivers_rel_path)
        head_waivers_text = _read_tree_file(repo, rev, waivers_rel_path)
        active_waivers, waiver_findings = parse_waivers_text(
            base_waivers_text, waivers_rel_path, current_time.date()
        )
        findings.extend(waiver_findings)
        if base_waivers_text != head_waivers_text:
            waivers_changed = True
            proposed_waivers, proposed_findings = parse_waivers_text(
                head_waivers_text, waivers_rel_path, current_time.date()
            )
            findings.extend(proposed_findings)
            findings.append(
                Finding(
                    REVIEW,
                    "waivers modified",
                    waivers_rel_path,
                    "advisory waivers changed; reviewer must verify every waiver entry",
                )
            )
    else:
        raw_waivers = _read_tree_file(repo, None, waivers_rel_path)
        active_waivers, waiver_findings = parse_waivers_text(
            raw_waivers, waivers_rel_path, current_time.date()
        )
        findings.extend(waiver_findings)

    # In --diff mode, trust workspace exemptions and zizmor's unpinned-uses
    # allowlist from the base branch so a PR cannot widen exemptions for itself.
    policy_rev = merge_base if merge_base is not None else rev
    workspace_paths = parse_workspace_paths(_read_tree_file(repo, policy_rev, "pyproject.toml"))
    uv_text = _read_tree_file(repo, rev, "uv.lock")
    npm_text = _read_tree_file(repo, rev, "frontend/package-lock.json")
    npmrc_text = _read_tree_file(repo, rev, "frontend/.npmrc")
    has_shrinkwrap = _read_tree_file(repo, rev, "frontend/npm-shrinkwrap.json") is not None
    zizmor_text = _read_tree_file(repo, policy_rev, ".github/zizmor.yml")

    pypi_pkgs = parse_uv_lock(uv_text, workspace_paths=workspace_paths)
    npm_pkgs, npm_parse_findings = parse_npm_lock(npm_text)
    findings.extend(npm_parse_findings)
    allowlist = parse_zizmor_unpinned_allowlist(zizmor_text)

    actions, docker_images = _collect_workflow_and_docker_refs(repo, rev)

    findings.extend(
        check_lockfile_integrity(pypi_pkgs, npm_pkgs, npmrc_text, has_npm_shrinkwrap=has_shrinkwrap)
    )
    findings.extend(check_workflow_pins(actions, allowlist))
    findings.extend(check_docker_images(docker_images))

    changed: list[tuple[Package | None, Package]] = []
    if merge_base is not None:
        base_ws = parse_workspace_paths(_read_tree_file(repo, merge_base, "pyproject.toml"))
        base_pypi = parse_uv_lock(
            _read_tree_file(repo, merge_base, "uv.lock"), workspace_paths=base_ws
        )
        base_npm, _ = parse_npm_lock(
            _read_tree_file(repo, merge_base, "frontend/package-lock.json")
        )
        uv_diff_findings, uv_changed = diff_packages(base_pypi, pypi_pkgs, "uv.lock")
        npm_diff_findings, npm_changed = diff_packages(
            base_npm, npm_pkgs, "frontend/package-lock.json"
        )
        findings.extend(uv_diff_findings)
        findings.extend(npm_diff_findings)
        changed = uv_changed + npm_changed

        base_actions, _ = _collect_workflow_and_docker_refs(repo, merge_base)

        pypi_meta: dict[str, dict[str, Any]] = {}
        if online:
            # Changed/added packages are ALWAYS checked against trusted base
            # waivers so a PR cannot waive an advisory it introduces.
            changed_pkgs = [new for _, new in changed]
            osv_findings, osv_inc = check_osv(changed_pkgs, active_waivers)
            findings.extend(osv_findings)
            incomplete = incomplete or osv_inc

            # When waivers themselves changed, also run a full OSV scan on all
            # unchanged packages using the validated proposed waivers so
            # removing or weakening coverage is exercised immediately.
            if waivers_changed:
                changed_keys = {p.key for p in changed_pkgs}
                unchanged_pkgs = [
                    p
                    for p in list(pypi_pkgs.values()) + list(npm_pkgs.values())
                    if p.key not in changed_keys
                ]
                w_findings, w_inc = check_osv(unchanged_pkgs, proposed_waivers)
                findings.extend(w_findings)
                incomplete = incomplete or w_inc

            pypi_findings, pypi_meta, pypi_inc = check_pypi_metadata(
                changed_pkgs, verify_digests=True
            )
            findings.extend(pypi_findings)
            incomplete = incomplete or pypi_inc

            findings.extend(
                check_changed_action_age(
                    base_actions, actions, min_age_days=min_age_days, now=current_time
                )
            )

        sig_findings, sig_inc = check_changed_release_signals(
            changed,
            min_age_days=min_age_days,
            now=current_time,
            online=online,
            pypi_metadata=pypi_meta,
        )
        findings.extend(sig_findings)
        incomplete = incomplete or sig_inc
    elif online:
        all_pkgs = list(pypi_pkgs.values()) + list(npm_pkgs.values())
        osv_findings, osv_inc = check_osv(all_pkgs, active_waivers)
        findings.extend(osv_findings)
        incomplete = incomplete or osv_inc

        pypi_findings, _, pypi_inc = check_pypi_metadata(
            list(pypi_pkgs.values()), verify_digests=False
        )
        findings.extend(pypi_findings)
        incomplete = incomplete or pypi_inc

    order = {BLOCK: 0, REVIEW: 1}
    deduped = tuple(
        sorted(set(findings), key=lambda f: (order[f.severity], f.where, f.rule, f.detail))
    )
    return AuditSummary(
        pypi_count=sum(1 for p in pypi_pkgs.values() if not p.local),
        npm_count=sum(1 for p in npm_pkgs.values() if not p.local),
        action_count=len(actions),
        docker_count=len(docker_images),
        changed_count=len(changed),
        findings=deduped,
        waived_count=len(active_waivers),
        incomplete=incomplete,
    )


def format_markdown(summary: AuditSummary, *, mode: str, online: bool) -> str:
    blocks = [f for f in summary.findings if f.severity == BLOCK]
    reviews = [f for f in summary.findings if f.severity == REVIEW]
    if blocks:
        status = "FAIL"
    elif summary.incomplete:
        status = "INCOMPLETE"
    elif reviews:
        status = "REVIEW"
    else:
        status = "PASS"
    lines = [
        f"## Dependency security audit ({mode}, {'online' if online else 'offline'}): {status}",
        "",
        f"Checked {summary.pypi_count} PyPI packages, {summary.npm_count} npm packages, "
        f"{summary.action_count} workflow actions, and {summary.docker_count} container images.",
    ]
    if mode == "diff":
        lines.append(f"Changed or added packages in diff: {summary.changed_count}.")
    if summary.waived_count:
        lines.append(f"Active time-bounded waivers: {summary.waived_count}.")
    if summary.incomplete:
        lines.append("Online coverage was incomplete; see findings below.")
    if not summary.findings:
        lines += ["", "No blocking or review findings."]
        return "\n".join(lines) + "\n"

    for heading, group in (("Blocking", blocks), ("Review", reviews)):
        if not group:
            continue
        lines += [
            "",
            f"### {heading} ({len(group)})",
            "",
            "| Rule | Where | Detail |",
            "|---|---|---|",
        ]
        for f in group:
            detail = f.detail.replace("|", "\\|").replace("`", "'")
            lines.append(f"| {f.rule} | `{f.where}` | {detail} |")
    return "\n".join(lines) + "\n"


def emit_annotations(findings: Iterable[Finding]) -> None:
    for f in findings:
        level = "error" if f.severity == BLOCK else "warning"
        msg = f"{f.rule} ({f.where}): {f.detail}".replace("%", "%25").replace("\n", "%0A")
        print(f"::{level} title=Dependency Audit::{msg}")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Verify locked dependencies and pins.")
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--online", action="store_true", help="query OSV, PyPI and npm registries")
    parser.add_argument("--diff", metavar="BASE", help="audit changes since merge-base with BASE")
    parser.add_argument("--head", default="HEAD", help="head revision for --diff mode")
    parser.add_argument(
        "--min-age-days",
        type=int,
        default=DEFAULT_MIN_AGE_DAYS,
        help=f"minimum release age in days for --diff mode (default {DEFAULT_MIN_AGE_DAYS})",
    )
    parser.add_argument(
        "--waivers",
        type=Path,
        default=None,
        help="optional TOML file of time-bounded advisory waivers",
    )
    parser.add_argument("--markdown-out", type=Path, help="write Markdown report to this file")
    parser.add_argument(
        "--fail-on",
        choices=(BLOCK, REVIEW),
        default=BLOCK,
        help="minimum severity that returns exit code 1 (default: block)",
    )
    args = parser.parse_args(argv)

    summary = run_audit(
        args.repo,
        online=args.online,
        diff_base=args.diff,
        head_rev=args.head if args.diff else None,
        min_age_days=args.min_age_days,
        waivers_path=args.waivers,
    )
    mode = "diff" if args.diff else "full"
    report = format_markdown(summary, mode=mode, online=args.online)
    print(report)

    if args.markdown_out:
        args.markdown_out.write_text(report, encoding="utf-8")

    if os.environ.get("GITHUB_ACTIONS") == "true":
        emit_annotations(summary.findings)
        summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_file:
            with open(summary_file, "a", encoding="utf-8") as handle:
                handle.write(report)

    has_block = any(f.severity == BLOCK for f in summary.findings)
    has_review = any(f.severity == REVIEW for f in summary.findings)
    if has_block:
        return 1
    if summary.incomplete:
        return 2
    if args.fail_on == REVIEW and has_review:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
