#!/usr/bin/env python3
"""Regenerate aionanit/proto/nanit_pb2.py from proto/nanit.proto.

    uv run python packages/aionanit/scripts/generate_proto.py [--out DIR]

Needs protoc 29.5 on PATH (or its path in $PROTOC), the version CI's drift
check pins, and ruff from the project environment. Two steps after protoc
make the committed file:

1. The gencode version check goes from protoc's 5.29.5 to the 6.30.0 the
   committed module has always declared, with the comment it carries. The
   serialized descriptor doesn't depend on it.
2. ruff format with the repo's config.

nanit_pb2.pyi is maintained by hand: protoc's --pyi_out stub types enum
fields as enum classes, and the callers that pass ints then fail mypy strict.
This script doesn't write it and CI's drift check leaves it out, so update it
by hand when nanit.proto changes.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PROTO_DIR = ROOT / "packages" / "aionanit" / "proto"
OUT_DIR = ROOT / "packages" / "aionanit" / "aionanit" / "proto"
PROTOC_VERSION = "29.5"

# What protoc PROTOC_VERSION writes; update it when PROTOC_VERSION changes.
PROTOC_GENCODE = (
    "# Protobuf Python Version: 5.29.5\n",
    "_runtime_version.ValidateProtobufRuntimeVersion(\n"
    "    _runtime_version.Domain.PUBLIC,\n"
    "    5,\n"
    "    29,\n"
    "    5,\n",
)
LOWERED_GENCODE = (
    "# Protobuf Python Version: 6.30.0\n",
    "\n"
    "# Gencode version lowered to 6.30.0 for compatibility with Home Assistant's\n"
    "# protobuf runtime (which may ship an older 6.x version than the dev machine).\n"
    "# The serialized DESCRIPTOR is version-independent; only this check is affected.\n"
    "_runtime_version.ValidateProtobufRuntimeVersion(\n"
    "    _runtime_version.Domain.PUBLIC,\n"
    "    6,\n"
    "    30,\n"
    "    0,\n",
)


def set_gencode_version(source: str) -> str:
    """Swap protoc 29.5's gencode version for the one the committed module declares."""
    for old, new in zip(PROTOC_GENCODE, LOWERED_GENCODE, strict=True):
        if source.count(old) != 1:
            sys.exit(
                f"protoc output changed shape, expected once: {old.splitlines()[0]!r}"
                " (update PROTOC_GENCODE when PROTOC_VERSION changes)"
            )
        source = source.replace(old, new)
    return source


def postprocess(source: str) -> str:
    """Turn protoc's nanit_pb2.py into the committed module."""
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "format",
            f"--config={ROOT / 'pyproject.toml'}",
            "-",
        ],
        input=set_gencode_version(source),
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    ).stdout


def main() -> None:
    """Run protoc and write the committed form of its output."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=OUT_DIR, help="where to write nanit_pb2.py")
    out_dir: Path = parser.parse_args().out

    protoc = shutil.which(os.environ.get("PROTOC") or "protoc")
    if not protoc:
        sys.exit(f"protoc not found; install protoc {PROTOC_VERSION} or set PROTOC")
    version = subprocess.run(
        [protoc, "--version"], check=False, capture_output=True, text=True
    ).stdout.strip()
    if version != f"libprotoc {PROTOC_VERSION}":
        sys.exit(f"need libprotoc {PROTOC_VERSION}, found {version or 'nothing'} at {protoc}")

    with tempfile.TemporaryDirectory() as raw:
        result = subprocess.run(
            [
                protoc,
                f"--proto_path={PROTO_DIR}",
                f"--python_out={raw}",
                str(PROTO_DIR / "nanit.proto"),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            sys.exit(result.stderr or f"protoc exited {result.returncode}")
        source = (Path(raw) / "nanit_pb2.py").read_text()

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "nanit_pb2.py").write_text(postprocess(source))


if __name__ == "__main__":
    main()
