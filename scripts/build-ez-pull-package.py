#!/usr/bin/env python3
"""Build the Ez Pull control-program self-update package.

The tar passes the normal server upload validation (``manifest.yaml`` and a
no-op ``compose.yaml``) while carrying the ``ez_pull.py`` entry point shim and
the ``ez-pull`` package. Node self-update extracts the whole bundle, verifies
every listed checksum, and compiles the staged Python before installing it.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import re
import tarfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ENTRY = "ez_pull.py"
BINARY_ENTRY = "ez-pull"
PACKAGE = "ez_pull"


def read_app_version() -> str:
    text = (ROOT / PACKAGE / "constants.py").read_text(encoding="utf-8")
    match = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return match.group(1) if match else "0.3.0"


def collect_files(single: bool = False, binary: str | None = None) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    if binary:
        entry = Path(binary)
        if not entry.is_file():
            raise SystemExit(f"{entry} not found")
        files[BINARY_ENTRY] = entry.read_bytes()
        return files
    if single:
        entry = ROOT / "dist" / "single" / ENTRY
        if not entry.is_file():
            raise SystemExit(f"{entry} not found; run scripts/build-ez-pull-single.py first")
        files[ENTRY] = entry.read_bytes()
        return files

    entry = ROOT / ENTRY
    if not entry.is_file():
        raise SystemExit(f"{ENTRY} not found")
    files[ENTRY] = entry.read_bytes()

    package_dir = ROOT / PACKAGE
    if not package_dir.is_dir():
        raise SystemExit(f"{PACKAGE} package directory not found")
    for path in sorted(package_dir.rglob("*.py")):
        relative = path.relative_to(ROOT).as_posix()
        if "__pycache__" in path.parts:
            continue
        files[relative] = path.read_bytes()

    return files


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the Ez Pull control self-update package")
    parser.add_argument("--version", default=None, help="version to stamp; defaults to APP_VERSION")
    parser.add_argument("--arch", default="arm64", choices=["amd64", "arm64"], help="manifest architecture")
    parser.add_argument("--output", default=None, help="output directory")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--single", action="store_true", help="package the single-file relay/edge build instead of the layered package")
    group.add_argument("--binary", default=None, help="package a compiled ez-pull relay/edge binary")
    args = parser.parse_args()

    version = args.version or read_app_version()
    files = collect_files(single=args.single, binary=args.binary)
    checksums = "\n".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}" for name, data in sorted(files.items())
    ) + "\n"

    out_dir = Path(args.output or (ROOT / "dist" / "single-pkg" if args.single else ROOT / "dist"))
    out_dir.mkdir(parents=True, exist_ok=True)
    package = out_dir / f"ez-pull-{version}-{args.arch}.tar"

    entries = {
        **files,
        "manifest.yaml": f"app: ez-pull\nversion: {version}\narch: {args.arch}\n".encode(),
        "compose.yaml": b"services: {}\n",
        "checksums.sha256": checksums.encode(),
    }
    with tarfile.open(package, "w") as archive:
        for name in sorted(entries):
            data = entries[name]
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if name in {ENTRY, BINARY_ENTRY} else 0o644
            archive.addfile(info, io.BytesIO(data))

    print(package.resolve())
    print(package.stat().st_size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
