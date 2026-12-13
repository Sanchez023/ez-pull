#!/usr/bin/env python3
"""Inspect and normalize a deployment package manifest.

This is a generic helper for the package format used by Ez Pull. It does not
know about any application-specific fields.

Examples:
    # Show manifest values and verify checksums.sha256
    python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz --verify

    # Add/update a SHA-256 field from a local file, rewrite checksums and repack
    python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz \
      --hash artifact_sha256=./build/artifact.bin --fix

    # Set a literal manifest value
    python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz \
      --set release_channel=stable --fix

    # Fail when a field is missing
    python3 scripts/package-manifest.py --package dist/demo-1.0.0.tar.gz \
      --require app --require version --require arch
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Iterable

CHECKSUM_LINE = re.compile(r"^([0-9a-fA-F]{64})\s+[* ](.+)$")
MANIFEST_LINE = re.compile(r"^\s*([A-Za-z0-9_][A-Za-z0-9_.-]*)\s*:\s*(.*?)\s*(?:#.*)?$")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_manifest(text: str) -> tuple[list[str], dict[str, str]]:
    lines = text.splitlines()
    values: dict[str, str] = {}
    for line in lines:
        match = MANIFEST_LINE.match(line)
        if match:
            values[match.group(1)] = match.group(2).strip().strip('"\'')
    return lines, values


def set_manifest_value(lines: list[str], key: str, value: str) -> bool:
    """Replace every existing ``key:`` line or append a new one.

    Returns True when the rendered manifest changes.
    """
    pattern = re.compile(rf"^(\s*{re.escape(key)}\s*:\s*)(.*?)(\s*(?:#.*)?)$")
    changed = False
    found = False
    for index, line in enumerate(lines):
        match = pattern.match(line)
        if not match:
            continue
        found = True
        updated = f"{match.group(1)}{value}{match.group(3)}"
        if updated != line:
            lines[index] = updated
            changed = True
    if not found:
        lines.append(f"{key}: {value}")
        changed = True
    return changed


def render_manifest(lines: list[str]) -> str:
    return "\n".join(lines).rstrip("\n") + "\n"


def update_checksums(root: Path) -> None:
    checksums = root / "checksums.sha256"
    kept: list[str] = []
    if checksums.exists():
        for line in checksums.read_text(encoding="utf-8").splitlines():
            match = CHECKSUM_LINE.match(line.strip())
            if not match:
                continue
            relative = match.group(2).strip()
            if _safe_relative(relative) is None or relative.lstrip("./") == "manifest.yaml":
                continue
            kept.append(line.strip())
    digest = sha256_file(root / "manifest.yaml")
    kept.append(f"{digest}  manifest.yaml")
    kept.sort(key=lambda item: item.split(None, 1)[-1])
    checksums.write_text("\n".join(kept) + "\n", encoding="utf-8", newline="\n")


def _safe_relative(value: str) -> str | None:
    relative = value.replace("\\", "/").strip()
    if not relative or relative.startswith("/") or ".." in Path(relative).parts:
        return None
    return relative.lstrip("./")


def verify_checksums(root: Path) -> dict:
    checksums = root / "checksums.sha256"
    result = {"present": checksums.exists(), "checked": 0, "errors": []}
    if not checksums.exists():
        return result
    for line in checksums.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = CHECKSUM_LINE.match(line)
        if not match:
            result["errors"].append({"path": "", "error": f"invalid checksum line: {line}"})
            continue
        expected, raw_path = match.groups()
        relative = _safe_relative(raw_path)
        if relative is None:
            result["errors"].append({"path": raw_path, "error": "unsafe checksum path"})
            continue
        target = root / relative
        if not target.is_file():
            result["errors"].append({"path": relative, "error": "file not found"})
            continue
        actual = sha256_file(target)
        result["checked"] += 1
        if actual.lower() != expected.lower():
            result["errors"].append({"path": relative, "error": "checksum mismatch"})
    return result


def extract(package: Path, destination: Path) -> None:
    with tarfile.open(package, "r:*") as archive:
        try:
            archive.extractall(destination, filter="data")
        except TypeError:
            archive.extractall(destination)


def _archive_mode(package: Path) -> str:
    name = package.name.lower()
    return "w:gz" if name.endswith((".tar.gz", ".tgz")) else "w"


def repack(root: Path, package: Path) -> None:
    temporary = package.with_name(package.name + ".tmp")
    try:
        with tarfile.open(temporary, _archive_mode(package)) as archive:
            for path in sorted(root.rglob("*")):
                relative = path.relative_to(root).as_posix()
                info = archive.gettarinfo(str(path), arcname=relative)
                if path.is_file():
                    with path.open("rb") as stream:
                        archive.addfile(info, stream)
                else:
                    archive.addfile(info)
        os.replace(temporary, package)
    finally:
        temporary.unlink(missing_ok=True)


def _parse_assignment(value: str, option: str) -> tuple[str, str]:
    key, separator, assigned = value.partition("=")
    key = key.strip()
    if not separator or not key:
        raise SystemExit(f"{option} expects KEY=VALUE, got: {value}")
    return key, assigned.strip()


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect and normalize a deployment package manifest")
    parser.add_argument("--package", required=True, type=Path, help="package .tar / .tar.gz / .tgz")
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="set a literal manifest value (repeatable)")
    parser.add_argument("--hash", action="append", default=[], metavar="KEY=PATH", help="set a manifest field to the SHA-256 of a local file (repeatable)")
    parser.add_argument("--require", action="append", default=[], metavar="KEY", help="fail when a manifest field is missing (repeatable)")
    parser.add_argument("--verify", action="store_true", help="verify checksums.sha256 against files in the package")
    parser.add_argument("--fix", action="store_true", help="write manifest/checksums changes back to the package")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)

    if not args.package.is_file():
        print(f"package not found: {args.package}", file=sys.stderr)
        return 2

    assignments: dict[str, str] = {}
    for item in args.set:
        key, value = _parse_assignment(item, "--set")
        assignments[key] = value
    for item in args.hash:
        key, source = _parse_assignment(item, "--hash")
        source_path = Path(source)
        if not source_path.is_file():
            print(f"hash source not found for {key}: {source_path}", file=sys.stderr)
            return 2
        assignments[key] = sha256_file(source_path)

    with tempfile.TemporaryDirectory(prefix="ez-pull-manifest-") as tmp:
        root = Path(tmp)
        try:
            extract(args.package, root)
        except (tarfile.TarError, OSError) as exc:
            print(f"cannot extract package: {exc}", file=sys.stderr)
            return 2

        manifest_path = root / "manifest.yaml"
        if not manifest_path.is_file():
            print("manifest.yaml not found in package", file=sys.stderr)
            return 2
        lines, values = read_manifest(manifest_path.read_text(encoding="utf-8"))

        changed: list[str] = []
        for key, value in assignments.items():
            line_changed = set_manifest_value(lines, key, value)
            if values.get(key) != value or line_changed:
                changed.append(key)
        final_values = dict(values)
        final_values.update(assignments)

        missing = [key for key in args.require if not str(final_values.get(key) or "").strip()]
        checksums = verify_checksums(root) if args.verify else {"present": (root / "checksums.sha256").exists(), "checked": 0, "errors": []}
        need_fix = bool(changed)
        summary = {
            "package": str(args.package),
            "manifest": {key: final_values[key] for key in ("app", "version", "arch") if final_values.get(key)},
            "values": final_values,
            "changed": sorted(set(changed)),
            "missing": missing,
            "checksums": checksums,
            "updated": False,
        }

        def emit() -> None:
            if args.json:
                print(json.dumps(summary, ensure_ascii=False, indent=2))
            else:
                print(f"package: {summary['package']}")
                for key in ("app", "version", "arch"):
                    if summary["manifest"].get(key):
                        print(f"{key}: {summary['manifest'][key]}")
                print(f"changed: {', '.join(summary['changed']) or 'none'}")
                print(f"missing: {', '.join(summary['missing']) or 'none'}")
                if args.verify:
                    print(f"checksums checked: {checksums['checked']}, errors: {len(checksums['errors'])}")
                    for error in checksums["errors"]:
                        print(f"  {error['path'] or '-'}: {error['error']}", file=sys.stderr)

        if missing or checksums["errors"]:
            emit()
            return 2
        if not need_fix:
            emit()
            return 0
        if not args.fix:
            emit()
            print("run with --fix to update the package", file=sys.stderr)
            return 1

        manifest_path.write_text(render_manifest(lines), encoding="utf-8", newline="\n")
        update_checksums(root)
        repack(root, args.package)
        summary["updated"] = True
        emit()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
