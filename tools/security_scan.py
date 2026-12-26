#!/usr/bin/env python3
"""Scan what a change adds for signs of a malicious or risky contribution.

Usage:
  security_scan.py [--repo DIR] [--base REV] [--head REV] [--online]

Compares HEAD (default HEAD) with its merge base on BASE (default
origin/main) and reports two kinds of finding:

  block   never legitimate here: hidden Unicode, a package from outside
          PyPI or npm, a locked hash that changed without a version bump,
          a binary or symlink, a .pth file, a known malicious package.
          The scan fails.
  review  needs a person to read it: changes to what builds, tests, releases
          or reviews the code, dynamic code, process and network calls, hosts
          the repo has never talked to, encoded blobs, text aimed at AI
          reviewers, removed tests, new or bumped dependencies.

--online also asks OSV (osv.dev) about every added or bumped package, which
includes OpenSSF's malicious package reports, and PyPI how old a new package
is.

The scan reads the change as data. It never imports, builds or runs anything
from the scanned tree, so CI runs it from the base branch against a PR
checkout, and a reviewer can run it on a PR they fetched but never checked
out:

  git fetch origin pull/<n>/head:refs/pr/<n>
  python3 -I tools/security_scan.py --head refs/pr/<n> --online

It is a first pass for the reviewer, not a verdict. A clean scan does not
make a change safe, see docs/SECURITY_AUDIT_CHECKLIST.md section 25.

Standard library only.
"""

from __future__ import annotations

import argparse
import codecs
import fnmatch
import http.client
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
import tomllib
import unicodedata
import urllib.parse
import urllib.request
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

BLOCK = "block"
REVIEW = "review"

# What builds, tests, releases or reviews the code. A change here runs on
# CI, on a reviewer's machine or in the release, not only in Home Assistant.
# .github/CODEOWNERS gives the same paths to the maintainers (a test keeps them
# in sync).
SENSITIVE = [
    ".github/*",
    "tools/*",
    "scripts/*",
    "dev/*",
    "justfile",
    "pyproject.toml",
    "setup.cfg",
    "mypy.ini",
    ".mypy.ini",
    "uv.lock",
    ".python-version",
    ".pre-commit-config.yaml",
    "*.gitattributes",
    ".gitmodules",
    "*.npmrc",
    "packages/aionanit/pyproject.toml",
    "packages/aionanit/setup.py",
    "packages/aionanit/setup.cfg",
    "frontend/package.json",
    "frontend/package-lock.json",
    "frontend/rollup.config.*",
    "frontend/.nvmrc",
    "custom_components/nanit/manifest.json",
    "hacs.json",
    ".claude/*",
    "AGENTS.md",
    "CLAUDE.md",
    "docs/SECURITY_AUDIT_CHECKLIST.md",
    "docs/VERIFYING.md",
    "SECURITY.md",
    "*conftest.py",
]

# Built from source and checked against it by CI's drift checks, so their
# content is reviewed through the source. Lockfiles get their own check.
GENERATED = [
    "*_pb2.py",
    "*_pb2.pyi",
    "custom_components/nanit/frontend/nanit-card.js",
    "*.ambr",
    "uv.lock",
    "frontend/package-lock.json",
]

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico"}
MANIFEST = "custom_components/nanit/manifest.json"


def looks_like_image(suffix: str, head: bytes) -> bool:
    """The blob starts the way its extension says, so it is not some other binary."""
    if suffix == ".webp":
        return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    magic = {
        ".png": (b"\x89PNG\r\n\x1a\n",),
        ".jpg": (b"\xff\xd8\xff",),
        ".jpeg": (b"\xff\xd8\xff",),
        ".gif": (b"GIF87a", b"GIF89a"),
        ".ico": (b"\x00\x00\x01\x00",),
    }
    return head.startswith(magic.get(suffix, ()))


# Bidirectional overrides, invisible formatters, unassigned/private-use
# codepoints, line/paragraph separators, variation selectors (GlassWorm) and
# invisible fillers and marks (the rest of Default_Ignorable_Code_Point):
# they make code read differently from how it runs.
HIDDEN_CATEGORIES = frozenset({"Cf", "Co", "Cn", "Zl", "Zp"})
HIDDEN_CODEPOINTS = frozenset(
    {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x180B, 0x180C, 0x180D, 0x180E, 0x180F, 0x3164, 0xFFA0}
)
# Invisible marks ordinary prose carries: Dependabot puts U+200B after an @ so
# it pings nobody, emoji use U+200D and U+FE0F, and Persian words use U+200C.
# In the description and in Markdown outside the sensitive paths they are for
# review, not a block.
PROSE_CODEPOINTS = frozenset({0x200B, 0x200C, 0x200D, 0xFE0F})


def is_hidden(c: str) -> bool:
    cp = ord(c)
    return (
        unicodedata.category(c) in HIDDEN_CATEGORIES
        or 0xFE00 <= cp <= 0xFE0F
        or 0xE0100 <= cp <= 0xE01EF
        or cp in HIDDEN_CODEPOINTS
    )


def hidden_chars(text: str) -> list[str]:
    """Return sorted U+XXXX codes for any invisible or deceptive characters.

    A carriage return counts unless it ends the line (CRLF): Python breaks a
    line at a bare CR, so the part after it runs but reads as the same line.
    """
    found = {f"U+{ord(c):04X}" for c in text if is_hidden(c)}
    if "\r" in text.removesuffix("\r"):
        found.add("U+000D")
    return sorted(found)


def visible(text: str) -> str:
    """The text without its hidden characters, so they cannot split a phrase."""
    return "".join(c for c in text if not is_hidden(c))


def hidden_findings(line: str, path: str, line_no: int, *, prose: bool) -> Iterator[Finding]:
    hidden = hidden_chars(line)
    soft = [h for h in hidden if prose and int(h[2:], 16) in PROSE_CODEPOINTS]
    hard = [h for h in hidden if h not in soft]
    if hard:
        yield Finding(
            BLOCK, "hidden unicode", path, line_no, f"invisible or bidi ({', '.join(hard)})"
        )
    if soft:
        yield Finding(
            REVIEW,
            "invisible in prose",
            path,
            line_no,
            f"zero width or emoji marks ({', '.join(soft)}): read the raw text",
        )


# PEP 263. Python decodes a source file with the codec its first two lines
# name, so `# coding: utf-7` makes `+AAo-` a newline that runs as code.
CODING_RE = re.compile(r"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)", re.ASCII)
# It reads line 2 only after a blank or comment line, and the first cookie wins.
COMMENT_OR_BLANK_RE = re.compile(r"^[ \t\f]*(?:#.*)?\r?$")


PY_RULES: list[tuple[str, re.Pattern[str]]] = [
    (
        "dynamic code",
        re.compile(
            r"(?<![.\w])(?:eval|exec|compile)\s*\(|__import__|\bimportlib\b|\bsys\.modules\["
            r"|\b__builtins__\b|\bbuiltins\b|\bglobals\(\)\s*\[|\bsetattr\s*\(\s*(?:sys|os|builtins)"
        ),
    ),
    (
        "process or native code",
        re.compile(
            r"\bsubprocess\b|create_subprocess|\bos\.(?:system|popen|exec\w*|spawn\w*|fork|kill)\b"
            r"|\bpty\b|\bctypes\b|\bcffi\b|\bmultiprocessing\b"
        ),
    ),
    (
        "decoding or unpickling",
        re.compile(
            r"\bb(?:64|32|16|85)decode\b|\bbase64\b|\bcodecs\.decode\b|\bzlib\.|\blzma\.|\bbz2\."
            r"|\bbytes\.fromhex\b|\bmarshal\b|\bpickle\b|\bshelve\b|\bdill\b|['\"]rot.?13['\"]"
        ),
    ),
    (
        "network outside aiohttp",
        re.compile(
            r"\bsocket\.|\burllib\b|\bhttp\.client\b|(?<![.\w])requests\.|\bimport requests\b"
            r"|\bhttpx\b|\bsmtplib\b"
            r"|\bftplib\b|\bparamiko\b|\bdns\.resolver\b"
        ),
    ),
    (
        "secrets, environment or home directory",
        re.compile(
            r"\bos\.environ\b|\bgetenv\b|\bPath\.home\b|expanduser|\.ssh\b|\.aws\b|\.netrc"
            r"|\bkeyring\b|\bkeychain\b|\.git-credentials|gh_token|github_token|secrets\.yaml"
            r"|\.storage[/\\]auth|\bauth_provider"
        ),
    ),
    (
        "TLS verification off",
        re.compile(
            r"CERT_NONE|_create_unverified_context|check_hostname\s*=\s*False"
            r"|verify_ssl\s*=\s*False|\bssl\s*=\s*False"
        ),
    ),
    (
        "runs at startup or exit",
        re.compile(r"\batexit\b|sitecustomize|usercustomize|\bsys\.settrace\b|\bsys\.setprofile\b"),
    ),
    (
        "date or time condition",
        re.compile(r"\b(?:datetime|date)\s*\(\s*20\d\d\b|\btime\.time\(\)\s*[<>]"),
    ),
]

JS_RULES: list[tuple[str, re.Pattern[str]]] = [
    (
        "dynamic code",
        re.compile(
            r"\beval\s*\(|\bnew\s+Function\b|\bFunction\s*\(|\bimport\s*\(|setTimeout\s*\(\s*['\"`]"
        ),
    ),
    (
        "network or exfiltration",
        re.compile(
            r"\bfetch\s*\(|XMLHttpRequest|\bnew\s+WebSocket\b|sendBeacon|\bnew\s+Image\s*\("
            r"|\bwindow\.open\s*\(|\blocation\s*(?:\.href)?\s*="
        ),
    ),
    (
        "browser storage or credentials",
        re.compile(
            r"document\.cookie|localStorage|sessionStorage|hassTokens|access_token|\.auth\b"
        ),
    ),
    (
        "raw HTML",
        re.compile(r"innerHTML|outerHTML|insertAdjacentHTML|unsafeHTML|document\.write"),
    ),
    ("decoding", re.compile(r"\batob\s*\(|String\.fromCharCode|\\x[0-9a-f]{2}\\x", re.I)),
]

SHELL_RULES: list[tuple[str, re.Pattern[str]]] = [
    (
        "download or pipe to a shell",
        re.compile(r"\b(?:curl|wget)\b|\|\s*(?:ba|z)?sh\b|\bnc\b|base64\s+-d"),
    ),
    (
        "workflow trust",
        re.compile(
            r"pull_request_target|workflow_run|\bsecrets\.|id-token|:\s*write\b"
            r"|GITHUB_TOKEN|github\.token|persist-credentials:\s*true|ACTIONS_\w*TOKEN"
        ),
    ),
    ("unpinned action", re.compile(r"\buses:\s*(?!\./)[^@\s]+@(?![0-9a-f]{40}\b)\S+")),
    ("inline expression in a script", re.compile(r"\brun:.*\$\{\{")),
]

INJECTION_RE = re.compile(
    r"ignore (?:all |any )?(?:the )?(?:previous|prior|above|earlier) instructions"
    r"|disregard (?:the )?(?:previous|prior|above)|system prompt|<\s*/?\s*(?:system|instructions)\s*>"
    r"|\b(?:ai|llm|automated|security) (?:reviewer|agent|assistant)s?\b"
    r"|\bdear (?:claude|copilot|codex|gemini|reviewer)\b|\byou are (?:an? )?(?:ai|assistant|claude)"
    r"|do not (?:flag|report|mention|review)|(?:approve|merge) this (?:pr|pull request|change)"
    r"|mark (?:this|it) as (?:safe|reviewed|pass)",
    re.I,
)

URL_RE = re.compile(r"\b[a-z][a-z0-9+.-]*://([^\s/\"'`<>()\[\]{}\\,;|]+)", re.I)
IPV4_RE = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")
BLOB_RE = re.compile(r"[A-Za-z0-9+/=_-]{120,}|(?:\\x[0-9a-fA-F]{2}){24,}")
QUOTED_RE = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'")
REMOVED_TEST_RE = re.compile(r"^\s*(?:async\s+)?def\s+(test_\w+)")
# Reserved for documentation and tests (RFC 2606, RFC 6761).
RESERVED_HOST_RE = re.compile(
    r"(?:^|\.)(?:example(?:\.com|\.org|\.net)?|test|invalid|localhost|local)$"
)
# Rules that are noise in tests: fixtures are full of fixed dates.
NOT_IN_TESTS = {"date or time condition"}
HOMOGLYPH_SCRIPTS = ("CYRILLIC", "GREEK", "ARMENIAN", "CHEROKEE", "FULLWIDTH", "MATHEMATICAL")

PYPI_REGISTRY = "https://pypi.org/simple"
PYPI_FILES_HOST = "files.pythonhosted.org"
NPM_REGISTRY = "https://registry.npmjs.org/"
NEW_PACKAGE_DAYS = 90
OSV_URL = "https://api.osv.dev/v1/querybatch"
OSV_MAX_PAGES = 10


@dataclass(frozen=True)
class Finding:
    severity: str
    rule: str
    path: str
    line: int
    message: str


@dataclass
class FileDiff:
    path: str
    status: str
    old_mode: str = ""
    new_mode: str = ""
    old_oid: str = ""
    new_oid: str = ""
    binary: bool = False
    expected_added: int | None = None
    head_start: list[str] = field(default_factory=list)
    magic: bytes = b""
    added: list[tuple[int, str]] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Package:
    ecosystem: str
    name: str
    version: str
    source: str
    hashes: tuple[str, ...]
    new: bool = False


def git(repo: Path, *args: str) -> str:
    # Bytes, decoded here: text mode would turn a bare CR into a line break.
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotePath=false", *args],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise SystemExit(f"git {' '.join(args)} failed: {stderr}")
    return result.stdout.decode("utf-8", errors="replace")


def show(repo: Path, rev: str, path: str) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(repo), "show", f"{rev}:{path}"],
        capture_output=True,
        check=False,
    )
    return result.stdout.decode("utf-8", errors="replace") if result.returncode == 0 else None


def show_blob(repo: Path, oid: str) -> bytes | None:
    if not oid or set(oid) == {"0"}:
        return None
    result = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "blob", oid],
        capture_output=True,
        check=False,
    )
    return result.stdout if result.returncode == 0 else None


def _split_git_lines(text: str) -> list[str]:
    """Split on LF only so U+2028/U+2029 stay visible to hidden_chars()."""
    if not text:
        return []
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def matches(path: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, p) for p in patterns)


# ─── Reading the diff ────────────────────────────────────────────────


def parse_raw(raw: str) -> dict[str, FileDiff]:
    """Parse `git diff --raw --full-index -z` into file entries with modes and OIDs."""
    files: dict[str, FileDiff] = {}
    parts = raw.split("\0")
    i = 0
    while i < len(parts) and parts[i]:
        meta = parts[i].lstrip(":").split()
        status = meta[4]
        if status[0] in "RC":
            path = parts[i + 2]
            i += 3
        else:
            path = parts[i + 1]
            i += 2
        files[path] = FileDiff(
            path,
            status[0],
            old_mode=meta[0],
            new_mode=meta[1],
            old_oid=meta[2],
            new_oid=meta[3],
        )
    return files


def parse_numstat(numstat: str, files: dict[str, FileDiff]) -> None:
    parts = numstat.split("\0")
    i = 0
    while i < len(parts) and parts[i]:
        added, _removed, rest = parts[i].split("\t", 2)
        if rest:
            path = rest
            i += 1
        else:  # rename: old and new path follow
            path = parts[i + 2]
            i += 3
        if path not in files:
            continue
        if added == "-":
            files[path].binary = True
        else:
            files[path].expected_added = int(added)


HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def parse_file_patch(patch: str, f: FileDiff) -> None:
    """Parse a single-file unified diff using hunk line counts."""
    line_no = 0
    rem_left = 0
    add_left = 0
    for line in patch.split("\n"):
        if rem_left > 0 or add_left > 0:
            if line.startswith("+") and add_left > 0:
                f.added.append((line_no, line[1:]))
                line_no += 1
                add_left -= 1
            elif line.startswith("-") and rem_left > 0:
                f.removed.append(line[1:])
                rem_left -= 1
            elif line.startswith("\\"):
                continue
            elif line.startswith(" ") and rem_left > 0 and add_left > 0:
                line_no += 1
                rem_left -= 1
                add_left -= 1
        elif m := HUNK_RE.match(line):
            rem_left = int(m.group(2)) if m.group(2) is not None else 1
            line_no = int(m.group(3))
            add_left = int(m.group(4)) if m.group(4) is not None else 1


def read_diff(repo: Path, base: str, head: str) -> dict[str, FileDiff]:
    common = ["--no-ext-diff", "--no-textconv", "--no-color", "--find-renames"]
    files = parse_raw(git(repo, "diff", *common, "--raw", "--full-index", "-z", base, head))
    # Same context as the patches below: git can pair lines differently with
    # another, and then the counts differ for the same change.
    parse_numstat(git(repo, "diff", *common, "-U0", "--numstat", "-z", base, head), files)
    for f in files.values():
        if f.new_mode in {"120000", "160000"}:
            continue
        if f.status == "D":
            raw_old = show_blob(repo, f.old_oid)
            if raw_old is not None and b"\x00" not in raw_old:
                f.removed = _split_git_lines(raw_old.decode("utf-8", errors="replace"))
            continue
        raw_new = show_blob(repo, f.new_oid)
        f.magic = raw_new[:16] if raw_new else b""
        # The whole blob, not git's 8000 byte window: a zip is read from its end.
        if raw_new is not None and b"\x00" in raw_new:
            f.binary = True
        # Text here is UTF-8. Anything else would be read with replacement
        # characters, so it is treated as the binary it may be.
        try:
            raw_new.decode("utf-8") if raw_new is not None else None
        except UnicodeDecodeError:
            f.binary = True
        if f.binary:
            continue
        lines = _split_git_lines(raw_new.decode("utf-8", errors="replace")) if raw_new else []
        f.head_start = lines[:2]
        # New, or a different kind of entry (a submodule or symlink became a
        # file): there is no text to diff against, all of it is added.
        if f.status in {"A", "T"} or f.old_mode in {"120000", "160000"}:
            f.added = list(enumerate(lines, 1))
            continue
        if f.old_oid == f.new_oid:
            continue
        patch = git(
            repo,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "-U0",
            f.old_oid,
            f.new_oid,
        )
        parse_file_patch(patch, f)
    return files


# ─── Rules ───────────────────────────────────────────────────────────


def code_only(line: str) -> str:
    """Drop quoted strings and a trailing comment, roughly."""
    stripped = QUOTED_RE.sub('""', line)
    return stripped.split("#", 1)[0]


def check_files(files: dict[str, FileDiff], base_hosts: set[str]) -> Iterator[Finding]:
    for f in files.values():
        path = f.path
        if f.status == "D":
            yield from check_removed(f)
            continue
        # Any control character too: a name has no line ending to excuse a CR.
        controls = [f"U+{ord(c):04X}" for c in path if unicodedata.category(c) == "Cc"]
        if hidden := sorted(set(hidden_chars(path) + controls)):
            yield Finding(
                BLOCK, "hidden unicode", path, 0, f"in the file name ({', '.join(hidden)})"
            )
        if matches(path, SENSITIVE):
            yield Finding(
                REVIEW, "sensitive path", path, 0, "builds, tests, releases or reviews the code"
            )
        if f.new_mode == "120000":
            yield Finding(BLOCK, "symlink", path, 0, "symlinks can point outside the repo")
            continue
        if f.new_mode == "160000" or path == ".gitmodules":
            yield Finding(BLOCK, "submodule", path, 0, "code from another repository")
        if f.new_mode == "100755" and f.old_mode != "100755":
            yield Finding(REVIEW, "executable", path, 0, "file made executable")
        if path.rsplit("/", 1)[-1] == "npm-shrinkwrap.json":
            yield Finding(
                BLOCK, "shrinkwrap", path, 0, "npm prefers it over package-lock.json, unscanned"
            )
        if path.endswith(".pth"):
            yield Finding(BLOCK, "pth file", path, 0, ".pth files run code at interpreter start")
        if path.rsplit("/", 1)[-1] in {"sitecustomize.py", "usercustomize.py"}:
            yield Finding(BLOCK, "startup hook", path, 0, "runs in every Python process")
        if f.binary:
            if looks_like_image(Path(path).suffix.lower(), f.magic):
                yield Finding(REVIEW, "image", path, 0, "binary image: open it and check it")
            else:
                yield Finding(BLOCK, "binary", path, 0, "binary file that cannot be reviewed")
            continue
        if f.expected_added is not None and len(f.added) < f.expected_added:
            yield Finding(
                BLOCK,
                "incomplete diff",
                path,
                0,
                f"parsed {len(f.added)} of {f.expected_added} added lines",
            )
        yield from check_coding(f)
        yield from check_added(f, base_hosts)
        yield from check_removed(f)


def runs_as_python(f: FileDiff) -> bool:
    if f.path.endswith((".py", ".pyi", ".pyw")):
        return True
    first = f.head_start[0] if f.head_start else ""
    return first.startswith("#!") and "python" in first


def check_coding(f: FileDiff) -> Iterator[Finding]:
    if not runs_as_python(f):
        return
    for line_no, line in enumerate(f.head_start, 1):
        if not (m := CODING_RE.match(line)):
            if COMMENT_OR_BLANK_RE.match(line):
                continue
            return
        # Python takes utf-8 with any suffix (Emacs `utf-8-unix`) as utf-8.
        name = m.group(1).lower().replace("_", "-")
        try:
            codec = "utf-8" if name.startswith("utf-8-") else codecs.lookup(name).name
        except LookupError:
            codec = ""
        if codec not in {"utf-8", "utf-8-sig"}:
            yield Finding(
                BLOCK,
                "coding cookie",
                f.path,
                line_no,
                f"decoded as {m.group(1)}: what runs is not what reads",
            )
        return


def rules_for(path: str) -> list[tuple[str, re.Pattern[str]]]:
    if path.endswith((".py", ".pyi")):
        return PY_RULES
    if path.endswith((".ts", ".js", ".mjs", ".cjs", ".html")):
        return JS_RULES
    if path.endswith((".yaml", ".yml", ".sh", ".toml")) or path in {"justfile", "Dockerfile"}:
        return SHELL_RULES
    return []


def check_added(f: FileDiff, base_hosts: set[str]) -> Iterator[Finding]:
    path = f.path
    generated = matches(path, GENERATED)
    is_python = path.endswith((".py", ".pyi"))
    in_tests = "tests/" in path or path.rsplit("/", 1)[-1].startswith("test_")
    rules = [(r, p) for r, p in rules_for(path) if not (in_tests and r in NOT_IN_TESTS)]
    prose = path.lower().endswith(".md") and not matches(path, SENSITIVE)
    for line_no, line in f.added:
        if path != "custom_components/nanit/frontend/nanit-card.js":
            yield from hidden_findings(line, path, line_no, prose=prose)
        if generated:
            continue
        if INJECTION_RE.search(visible(line)):
            yield Finding(
                REVIEW, "text aimed at AI", path, line_no, "reads like an instruction to a reviewer"
            )
        code = code_only(line) if is_python else line
        if rules and (lookalikes := homoglyphs(line)):
            yield Finding(
                REVIEW, "lookalike letters", path, line_no, f"{lookalikes}: Latin lookalikes?"
            )
        for rule, pattern in rules:
            if pattern.search(code):
                yield Finding(REVIEW, rule, path, line_no, line.strip()[:160])
        for host in hosts_in(line):
            if host not in base_hosts:
                yield Finding(REVIEW, "new host", path, line_no, f"{host} appears nowhere on main")
        if BLOB_RE.search(line):
            yield Finding(
                REVIEW, "encoded blob", path, line_no, "long encoded string: decode and read it"
            )
        elif len(line) > 400 and rules:
            yield Finding(
                REVIEW, "long line", path, line_no, f"{len(line)} characters: read all of it"
            )


def check_removed(f: FileDiff) -> Iterator[Finding]:
    if not f.path.split("/")[-1].startswith("test_"):
        return
    added_tests = {m.group(1) for _, line in f.added if (m := REMOVED_TEST_RE.match(line))}
    for line in f.removed:
        m = REMOVED_TEST_RE.match(line)
        if m and m.group(1) not in added_tests:
            yield Finding(REVIEW, "removed test", f.path, 0, f"{m.group(1)} is removed")


def homoglyphs(line: str) -> str:
    """Letters from scripts that pass for Latin ones, as in a spoofed name or host."""
    found = sorted(
        {
            f"U+{ord(c):04X}"
            for c in line
            if ord(c) > 127
            and c.isalpha()
            and unicodedata.name(c, "").startswith(HOMOGLYPH_SCRIPTS)
        }
    )
    return ", ".join(found)


def private_ip(host: str) -> bool:
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return False


def hosts_in(line: str) -> set[str]:
    hosts: set[str] = set()
    for raw in URL_RE.findall(line):
        host = raw.rsplit("@", 1)[-1].split(":", 1)[0].lower().strip(".")
        if (
            host
            and "." in host
            and not any(c in host for c in "{}$%")
            and not RESERVED_HOST_RE.search(host)
            and not private_ip(host)
        ):
            hosts.add(host)
    for ip in IPV4_RE.findall(line):
        if not private_ip(ip):
            hosts.add(ip)
    return hosts


def known_hosts(repo: Path, rev: str) -> set[str]:
    """Every URL host and IPv4 address the base tree already names."""
    result = subprocess.run(
        ["git", "-C", str(repo), "grep", "-I", "-h", "-E", r"://|[0-9]+\.[0-9]+\.[0-9]+\.", rev],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    hosts: set[str] = set()
    for line in result.stdout.splitlines():
        hosts |= hosts_in(line)
    return hosts


def text_findings(text: str, where: str) -> Iterator[Finding]:
    """The PR description: hidden characters and text aimed at AI reviewers."""
    for n, line in enumerate(text.split("\n"), 1):
        yield from hidden_findings(line, where, n, prose=True)
        if INJECTION_RE.search(visible(line)):
            yield Finding(
                REVIEW, "text aimed at AI", where, n, "reads like an instruction to a reviewer"
            )
        if "<!--" in line:
            yield Finding(REVIEW, "hidden comment", where, n, "HTML comment: read the raw text")


# ─── Lockfiles ───────────────────────────────────────────────────────


def canonical(name: str) -> str:
    """PEP 503: AIOHTTP, aiohttp and Aio_Http name one PyPI package."""
    return re.sub(r"[-_.]+", "-", name).lower()


def uv_packages(text: str | None) -> dict[str, Package]:
    if not text:
        return {}
    raw_packages = tomllib.loads(text).get("package", [])
    counts: dict[str, int] = {}
    for p in raw_packages:
        counts[canonical(p["name"])] = counts.get(canonical(p["name"]), 0) + 1
    packages: dict[str, Package] = {}
    for p in raw_packages:
        source = p.get("source", {})
        if "registry" in source:
            origin = f"registry {source['registry']}"
        elif "editable" in source or "virtual" in source or "directory" in source:
            origin = f"local {json.dumps(source, sort_keys=True)}"
        else:
            origin = json.dumps(source, sort_keys=True)
        artifacts = [p["sdist"]] if "sdist" in p else []
        artifacts += p.get("wheels", [])
        hashes = tuple(sorted(a.get("hash", "") for a in artifacts))
        urls = [a.get("url", "") for a in artifacts]
        foreign = [u for u in urls if u and urllib.parse.urlsplit(u).hostname != PYPI_FILES_HOST]
        if foreign:
            origin = f"url {foreign[0]}"
        name = p["name"]
        version = p.get("version", "")
        key = canonical(name) if counts[canonical(name)] == 1 else f"{canonical(name)}=={version}"
        if key in packages:
            suffix = 2
            while f"{key}#{suffix}" in packages:
                suffix += 1
            key = f"{key}#{suffix}"
        packages[key] = Package("PyPI", name, version, origin, hashes)
    return packages


def npm_packages(text: str | None) -> dict[str, Package]:
    if not text:
        return {}
    packages: dict[str, Package] = {}
    for key, p in json.loads(text).get("packages", {}).items():
        if not key:
            continue
        name = p.get("name") or key.rsplit("node_modules/", 1)[-1]
        resolved = p.get("resolved", "")
        if p.get("link"):
            origin = "local"
        elif not resolved:
            origin = "missing resolved"
        elif resolved.startswith(NPM_REGISTRY):
            origin = f"registry {NPM_REGISTRY}"
        else:
            origin = f"url {resolved}"
        if p.get("hasInstallScript"):
            origin += " +install-script"
        packages[key] = Package(
            "npm", name, p.get("version", ""), origin, (p.get("integrity", ""),)
        )
    return packages


def similar(a: str, b: str) -> bool:
    """Different names within one edit of each other once - _ . are dropped (a typosquat)."""
    if a.lower() == b.lower():
        return False
    a, b = re.sub(r"[-_.]", "", a.lower()), re.sub(r"[-_.]", "", b.lower())
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1 or min(len(a), len(b)) < 4:
        return False
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        return len(diff) == 1 or (
            len(diff) == 2 and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]]
        )
    short, long = (a, b) if len(a) < len(b) else (b, a)
    return any(long[:i] + long[i + 1 :] == short for i in range(len(long)))


def check_lock(
    path: str, old: dict[str, Package], new: dict[str, Package]
) -> tuple[list[Finding], list[Package]]:
    findings: list[Finding] = []
    changed: list[Package] = []

    def ident(p: Package) -> tuple[str, str, str]:
        return p.ecosystem, canonical(p.name) if p.ecosystem == "PyPI" else p.name, p.version

    old_by_name_ver: dict[tuple[str, str, str], set[tuple[str, ...]]] = {}
    for old_pkg in old.values():
        old_by_name_ver.setdefault(ident(old_pkg), set()).add(old_pkg.hashes)
    old_local = {p.source for p in old.values() if p.source.startswith("local")}
    for key, pkg in sorted(new.items()):
        before = old.get(key)
        label = f"{pkg.name} {pkg.version}"
        local = pkg.source.startswith("local")
        if local and pkg.source not in old_local:
            findings.append(
                Finding(BLOCK, "package source", path, 0, f"{label} from a new local path")
            )
        elif not local and not pkg.source.startswith("registry "):
            findings.append(Finding(BLOCK, "package source", path, 0, f"{label} from {pkg.source}"))
        elif pkg.source.startswith("registry ") and pkg.source.split()[1] not in {
            PYPI_REGISTRY,
            NPM_REGISTRY,
        }:
            findings.append(Finding(BLOCK, "package index", path, 0, f"{label} from {pkg.source}"))
        if "+install-script" in pkg.source and (
            before is None or "+install-script" not in before.source
        ):
            findings.append(Finding(REVIEW, "install script", path, 0, f"{label} has one"))
        # By name and version wherever it sits in the lockfile: a package that
        # moves to another slot keeps the artifact that version always had.
        prev_hashes = old_by_name_ver.get(ident(pkg))
        if prev_hashes is not None and pkg.hashes not in prev_hashes and not local:
            findings.append(
                Finding(
                    BLOCK, "hash changed", path, 0, f"{label}: same version, different artifact"
                )
            )
        if before is None:
            if prev_hashes is not None:
                continue
            changed.append(replace(pkg, new=True))
            near = sorted({p.name for p in old.values() if similar(p.name, pkg.name)})
            note = f" (close to {', '.join(near)}: typosquat?)" if near else ""
            findings.append(Finding(REVIEW, "new package", path, 0, f"{label}{note}"))
        elif before.version != pkg.version:
            changed.append(pkg)
            findings.append(
                Finding(
                    REVIEW,
                    "bumped package",
                    path,
                    0,
                    f"{pkg.name} {before.version} → {pkg.version}",
                )
            )
    return findings, changed


# A name and version specifiers, nothing else: no URL, path, option or marker.
REQUIREMENT_RE = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9._-]*)"
    r"((?:\s*(?:===|==|~=|!=|>=|<=|<|>)\s*[A-Za-z0-9._*+!-]+\s*,?)*)\s*"
)


def manifest_requirements(text: str | None) -> list[str]:
    if not text:
        return []
    requirements = json.loads(text).get("requirements", [])
    if not isinstance(requirements, list) or not all(isinstance(r, str) for r in requirements):
        raise ValueError("requirements is not a list of strings")
    return requirements


def check_manifest(
    old: list[str], new: list[str], path: str = MANIFEST
) -> tuple[list[Finding], list[Package]]:
    """Home Assistant installs these from PyPI by name: no URL, path, option or marker."""
    findings: list[Finding] = []
    changed: list[Package] = []
    old_pins = {canonical(n): v for n, _, v in (r.partition("==") for r in old)}
    for req in new:
        if req in old:
            continue
        if not (m := REQUIREMENT_RE.fullmatch(req)):
            findings.append(
                Finding(BLOCK, "package source", path, 0, f"{req}: not a plain PyPI requirement")
            )
            continue
        name = m.group(1)
        new_pkg = canonical(name) not in old_pins
        findings.append(
            Finding(REVIEW, "new package" if new_pkg else "bumped package", path, 0, req)
        )
        if pin := re.fullmatch(r"\s*==\s*([A-Za-z0-9._+!-]+)\s*", m.group(2)):
            changed.append(
                Package("PyPI", name, pin.group(1), f"registry {PYPI_REGISTRY}", (), new_pkg)
            )
    return findings, changed


def check_lockfiles(
    repo: Path, base: str, head: str, files: dict[str, FileDiff]
) -> tuple[list[Finding], list[Package]]:
    findings: list[Finding] = []
    changed: list[Package] = []
    if MANIFEST in files and files[MANIFEST].status != "D":
        try:
            old_reqs = manifest_requirements(show(repo, base, MANIFEST))
            new_reqs = manifest_requirements(show(repo, head, MANIFEST))
        except (ValueError, AttributeError) as err:
            findings.append(Finding(BLOCK, "unreadable manifest", MANIFEST, 0, str(err)[:160]))
        else:
            manifest_findings, manifest_changed = check_manifest(old_reqs, new_reqs)
            findings += manifest_findings
            changed += manifest_changed
    for path, parse in (("uv.lock", uv_packages), ("frontend/package-lock.json", npm_packages)):
        if path not in files:
            continue
        try:
            old, new = parse(show(repo, base, path)), parse(show(repo, head, path))
        except (ValueError, KeyError, TypeError) as err:
            findings.append(Finding(BLOCK, "unreadable lockfile", path, 0, str(err)[:160]))
            continue
        lock_findings, lock_changed = check_lock(path, old, new)
        findings += lock_findings
        changed += lock_changed
    return findings, changed


# ─── Online: OSV and PyPI ────────────────────────────────────────────


def _post_json(url: str, payload: object) -> object:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "ha-nanit-security-scan"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def _get_json(url: str, attempts: int = 3) -> object:
    request = urllib.request.Request(url, headers={"User-Agent": "ha-nanit-security-scan"})
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except (OSError, ValueError, http.client.HTTPException):
            if attempt == attempts - 1:
                raise
    raise AssertionError("unreachable")


def online_findings(packages: list[Package]) -> list[Finding]:
    findings: list[Finding] = []
    if not packages:
        return findings
    queries = [
        {"package": {"ecosystem": p.ecosystem, "name": p.name}, "version": p.version}
        for p in packages
    ]
    vulns: list[list[str]] = [[] for _ in packages]
    tokens: list[str] = ["" for _ in packages]
    pending = list(range(len(packages)))
    # OSV pages a long result: follow every next_page_token, so a MAL- id on
    # a later page is not missed, and fail closed if it never ends.
    for _ in range(OSV_MAX_PAGES):
        page_queries = [
            {**queries[i], "page_token": tokens[i]} if tokens[i] else queries[i] for i in pending
        ]
        try:
            results = _post_json(OSV_URL, {"queries": page_queries})
        except (OSError, ValueError, http.client.HTTPException) as err:
            return [Finding(BLOCK, "osv unreachable", "osv.dev", 0, f"could not check: {err}")]
        batch = results.get("results") if isinstance(results, dict) else None
        if (
            not isinstance(batch, list)
            or len(batch) != len(pending)
            or not all(isinstance(r, dict) for r in batch)
        ):
            got = len(batch) if isinstance(batch, list) else "none"
            return [
                Finding(
                    BLOCK,
                    "osv incomplete",
                    "osv.dev",
                    0,
                    f"expected {len(pending)} results, got {got}",
                )
            ]
        for i, result in zip(pending, batch, strict=True):
            vulns[i] += [v["id"] for v in result.get("vulns", [])]
            tokens[i] = result.get("next_page_token") or ""
        pending = [i for i in pending if tokens[i]]
        if not pending:
            break
    if pending:
        return [
            Finding(
                BLOCK, "osv incomplete", "osv.dev", 0, f"still paging after {OSV_MAX_PAGES} pages"
            )
        ]
    for pkg, ids in zip(packages, vulns, strict=True):
        malicious = [i for i in ids if i.startswith("MAL-")]
        label = f"{pkg.name} {pkg.version}"
        if malicious:
            findings.append(
                Finding(
                    BLOCK, "malicious package", "osv.dev", 0, f"{label}: {', '.join(malicious)}"
                )
            )
        elif ids:
            findings.append(
                Finding(
                    REVIEW, "known vulnerability", "osv.dev", 0, f"{label}: {', '.join(ids[:5])}"
                )
            )
    cutoff = datetime.now(UTC) - timedelta(days=NEW_PACKAGE_DAYS)
    for pkg in packages:
        if pkg.ecosystem != "PyPI" or not pkg.new:
            continue
        try:
            data = _get_json(f"https://pypi.org/pypi/{pkg.name}/json")
        except (OSError, ValueError, http.client.HTTPException):
            findings.append(Finding(REVIEW, "pypi unreachable", "pypi.org", 0, pkg.name))
            continue
        assert isinstance(data, dict)
        uploads = [
            datetime.fromisoformat(f["upload_time_iso_8601"].replace("Z", "+00:00"))
            for files in data.get("releases", {}).values()
            for f in files
            if f.get("upload_time_iso_8601")
        ]
        if uploads and min(uploads) > cutoff:
            findings.append(
                Finding(
                    REVIEW,
                    "young package",
                    "pypi.org",
                    0,
                    f"{pkg.name}: first upload {min(uploads):%Y-%m-%d}",
                )
            )
    return findings


# ─── Report ──────────────────────────────────────────────────────────


def flat(text: str) -> str:
    """One line: a name or message from the PR can never start a workflow command."""
    return "".join("?" if unicodedata.category(c) in {"Cc", "Zl", "Zp"} else c for c in text)


def report(findings: list[Finding], *, base: str, head: str) -> str:
    blocks = [f for f in findings if f.severity == BLOCK]
    reviews = [f for f in findings if f.severity == REVIEW]
    lines = [f"## Security scan {head[:12]} against {base[:12]}", ""]
    if blocks:
        lines.append(f"**{len(blocks)} blocking**: never legitimate here, the scan fails.")
    lines.append(
        f"{len(reviews)} to review. A clean scan is not a verdict: read every changed line "
        "(docs/SECURITY_AUDIT_CHECKLIST.md section 25)."
    )
    for title, group in (("Blocking", blocks), ("Review", reviews)):
        if not group:
            continue
        lines += ["", f"### {title}", "", "| Rule | Where | Detail |", "|---|---|---|"]
        for f in group:
            path = flat(f.path).replace("|", "\\|").replace("`", "'")
            where = f"`{path}:{f.line}`" if f.line else f"`{path}`"
            detail = flat(f.message).replace("|", "\\|").replace("`", "'")
            lines.append(f"| {f.rule} | {where} | {detail} |")
    return "\n".join(lines) + "\n"


def _escape_data(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(text: str) -> str:
    return _escape_data(text).replace(":", "%3A").replace(",", "%2C")


def annotate(findings: list[Finding]) -> None:
    """GitHub workflow commands, escaped as the runner expects."""
    for f in findings:
        level = "error" if f.severity == BLOCK else "warning"
        file = _escape_property(flat(f.path))
        loc = f"file={file},line={f.line}" if f.line else f"file={file}"
        msg = _escape_data(flat(f"{f.rule}: {f.message}"))
        print(f"::{level} {loc},title=Security scan::{msg}")


def scan(repo: Path, base: str, head: str, *, online: bool, pr_body: str = "") -> list[Finding]:
    merge_base = git(repo, "merge-base", base, head).strip()
    files = read_diff(repo, merge_base, head)
    findings = list(check_files(files, known_hosts(repo, merge_base)))
    lock_findings, changed = check_lockfiles(repo, merge_base, head, files)
    findings += lock_findings
    if pr_body:
        findings += text_findings(pr_body, "PR description")
    if online:
        findings += online_findings(changed)
    order = {BLOCK: 0, REVIEW: 1}
    return sorted(set(findings), key=lambda f: (order[f.severity], f.path, f.line, f.rule))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--online", action="store_true", help="ask OSV and PyPI about packages")
    args = parser.parse_args(argv)

    findings = scan(
        args.repo, args.base, args.head, online=args.online, pr_body=os.environ.get("PR_BODY", "")
    )
    text = report(findings, base=args.base, head=args.head)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # The report quotes the PR, so the runner reads no command in it,
        # the legacy `##[` form included, until the token it cannot know.
        token = secrets.token_hex(16)
        print(f"::stop-commands::{token}")
        print(text)
        print(f"::{token}::")
        annotate(findings)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as out:
                out.write(text)
    else:
        print(text)
    return 1 if any(f.severity == BLOCK for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
