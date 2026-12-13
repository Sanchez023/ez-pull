#!/usr/bin/env python3
"""Build a compiled Ez Pull relay/edge control binary.

The relay/edge control program is first reduced to the standard-library-only
single-file build, then compiled with Nuitka. Nuitka does not cross-compile, so
the requested architecture must be built on a matching host or in a matching
Docker/QEMU container.

Examples:
    # Build ARM64 with Docker (works from Windows/Linux x86 with buildx+QEMU)
    python3 scripts/build-ez-pull-binary.py --arch arm64 --mode docker --package

    # Build natively on an ARM64 Linux builder
    python3 scripts/build-ez-pull-binary.py --arch arm64 --mode native --package
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import platform
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SINGLE_BUILDER = ROOT / "scripts" / "build-ez-pull-single.py"
SINGLE_OUTPUT = ROOT / "dist" / "single" / "ez_pull.py"
PACKAGE_BUILDER = ROOT / "scripts" / "build-ez-pull-package.py"
DOCKERFILE = ROOT / "Dockerfile.binary"
BINARY_NAME = "ez-pull"


def _host_arch() -> str:
    machine = platform.machine().lower()
    return {
        "aarch64": "arm64",
        "arm64": "arm64",
        "x86_64": "amd64",
        "amd64": "amd64",
    }.get(machine, machine)


def _build_single() -> Path:
    spec = importlib.util.spec_from_file_location("build_ez_pull_single", SINGLE_BUILDER)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {SINGLE_BUILDER}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = module.build()
    SINGLE_OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    SINGLE_OUTPUT.write_text(source, encoding="utf-8")
    print(f"single-file source: {SINGLE_OUTPUT.resolve()}")
    return SINGLE_OUTPUT


def _find_nuitka_output(output_dir: Path) -> Path:
    for name in (BINARY_NAME, f"{BINARY_NAME}.bin"):
        candidate = output_dir / name
        if candidate.is_file():
            return candidate
    # Nuitka may leave a .bin suffix depending on version/host.
    matches = sorted(output_dir.glob(f"{BINARY_NAME}*"))
    for candidate in matches:
        if candidate.is_file() and candidate.suffix in {"", ".bin", ".exe"}:
            return candidate
    raise SystemExit(f"Nuitka output not found in {output_dir}")


def _build_native(arch: str, output_dir: Path) -> Path:
    if _host_arch() != arch:
        raise SystemExit(
            f"native build requested for {arch}, but host is {platform.machine()}; "
            "use --mode docker or build on a matching Linux builder"
        )
    output_dir.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        "-m",
        "nuitka",
        "--onefile",
        "--assume-yes-for-downloads",
        "--remove-output",
        "--lto=no",
        "--jobs=2",
        f"--output-dir={output_dir}",
        f"--output-filename={BINARY_NAME}",
        str(SINGLE_OUTPUT),
    ]
    print("+ " + " ".join(command))
    try:
        subprocess.run(command, cwd=str(ROOT), check=True)
    except FileNotFoundError as exc:
        raise SystemExit("Nuitka is not installed; run: python3 -m pip install nuitka ordered-set zstandard") from exc
    produced = _find_nuitka_output(output_dir)
    target = output_dir / BINARY_NAME
    if produced != target:
        if target.exists():
            target.unlink()
        produced.replace(target)
    os.chmod(target, 0o755)
    return target


def _build_docker(arch: str, output_dir: Path, base_image: str | None = None) -> Path:
    platform_name = f"linux/{arch}"
    tag = f"ez-pull-binary:{arch}"
    output_dir.mkdir(parents=True, exist_ok=True)
    build_command = [
        "docker",
        "buildx",
        "build",
        "--platform",
        platform_name,
        "--build-arg",
        f"TARGET_PLATFORM={platform_name}",
    ]
    if base_image:
        build_command.extend(["--build-arg", f"BASE_IMAGE={base_image}"])
    build_command.extend([
        "-f",
        str(DOCKERFILE),
        "-t",
        tag,
        "--load",
        str(ROOT),
    ])
    print("+ " + " ".join(build_command))
    subprocess.run(build_command, cwd=str(ROOT), check=True)

    run_command = [
        "docker",
        "run",
        "--rm",
        "--platform",
        platform_name,
        "-v",
        f"{output_dir.resolve()}:/export",
        tag,
        "sh",
        "-c",
        f"cp -a /out/{BINARY_NAME} /export/{BINARY_NAME} && chmod 0755 /export/{BINARY_NAME}",
    ]
    print("+ " + " ".join(run_command))
    subprocess.run(run_command, cwd=str(ROOT), check=True)
    target = output_dir / BINARY_NAME
    if not target.is_file():
        raise SystemExit(f"compiled binary not found: {target}")
    return target


def _build_package(binary: Path, arch: str, output_dir: Path, version: str | None = None) -> Path:
    package_dir = output_dir / "package"
    command = [
        sys.executable,
        str(PACKAGE_BUILDER),
        "--binary",
        str(binary),
        "--arch",
        arch,
        "--output",
        str(package_dir),
    ]
    if version:
        command.extend(["--version", version])
    print("+ " + " ".join(command))
    subprocess.run(command, cwd=str(ROOT), check=True)
    packages = sorted(package_dir.glob(f"ez-pull-*-{arch}.tar"))
    if not packages:
        raise SystemExit(f"control package not found in {package_dir}")
    return packages[-1]


def main() -> int:
    parser = argparse.ArgumentParser(description="Build compiled Ez Pull relay/edge binary")
    parser.add_argument("--arch", default="arm64", choices=["arm64", "amd64"], help="target architecture")
    parser.add_argument("--output", default=None, help="output directory; defaults to dist/bin/<arch>")
    parser.add_argument(
        "--mode",
        default="auto",
        choices=["auto", "native", "docker"],
        help="auto uses native when host matches, otherwise Docker buildx",
    )
    parser.add_argument("--package", action="store_true", help="also build the control self-update package")
    parser.add_argument("--version", default=None, help="package version; defaults to APP_VERSION in constants.py")
    parser.add_argument(
        "--base-image",
        default=None,
        help="Docker base image for --mode docker; match the oldest target glibc, e.g. python:3.12-slim-bullseye",
    )
    args = parser.parse_args()

    output_dir = Path(args.output or (ROOT / "dist" / "bin" / args.arch))
    _build_single()

    mode = args.mode
    if mode == "auto":
        mode = "native" if _host_arch() == args.arch else "docker"

    if mode == "native":
        binary = _build_native(args.arch, output_dir)
    else:
        binary = _build_docker(args.arch, output_dir, base_image=args.base_image)

    print(f"binary: {binary.resolve()}")
    if args.package:
        package = _build_package(binary, args.arch, output_dir, version=args.version)
        print(f"control package: {package.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
