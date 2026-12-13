from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from .constants import (
    APP_VERSION,
    CONTROL_BINARY_FILENAMES,
    CONTROL_PROGRAM_FILENAME,
    LOG,
    SELF_UPDATE_GRACE_SECONDS,
)

PACKAGE_DIR_NAME = "ez_pull"
PROGRAM_FILENAMES = (
    *CONTROL_BINARY_FILENAMES,
    CONTROL_PROGRAM_FILENAME,
)
PACKAGE_DIR_NAMES = (PACKAGE_DIR_NAME,)
from .package_io import safe_extract
from .util import now_ms, version_key

def _program_path() -> Path:
    """Absolute path of the deployable Python script or compiled binary.

    ``EZ_PULL_PROGRAM`` lets install.sh pin the installed binary path,
    which is important for Nuitka onefile temp directories. Otherwise
    ``sys.executable``/``sys.argv[0]`` identify the single-file Python build or
    the compiled binary. The layered package reaches its sibling shim one
    directory up; in that case ``__file__`` is
    ``ez_pull/self_update.py``.
    """
    configured = os.environ.get("EZ_PULL_PROGRAM", "").strip()
    if configured:
        candidate = Path(configured).expanduser().resolve()
        if candidate.is_file():
            return candidate
    for candidate in (Path(sys.executable).resolve(), Path(sys.argv[0]).resolve()):
        if candidate.is_file() and candidate.name in PROGRAM_FILENAMES:
            return candidate
    here = Path(__file__).resolve()
    if here.is_file() and here.name in PROGRAM_FILENAMES:
        return here
    parent = here.parent.parent
    for name in PROGRAM_FILENAMES:
        candidate = parent / name
        if candidate.is_file():
            return candidate.resolve()
    return (parent / CONTROL_PROGRAM_FILENAME).resolve()


def _re_exec() -> None:
    """Replace this process with the newly installed Python script or binary."""
    program = _program_path()
    if program.suffix == ".py":
        os.execv(sys.executable, [sys.executable] + sys.argv)
    else:
        try:
            os.chmod(program, 0o755)
        except OSError:
            pass
        os.execv(str(program), [str(program)] + sys.argv[1:])


def _restore_backup_dir(backup: Path, program_path: Path) -> None:
    """Restore a self-update backup directory next to ``program_path``."""
    root = program_path.parent
    shim_backup = backup / program_path.name
    if shim_backup.exists():
        program_path.unlink(missing_ok=True)
        os.replace(shim_backup, program_path)
        os.chmod(program_path, 0o755)
    for name in PACKAGE_DIR_NAMES:
        package_dir = root / name
        package_backup = backup / name
        if package_backup.is_dir():
            if package_dir.exists():
                shutil.rmtree(package_dir)
            os.replace(package_backup, package_dir)
    shutil.rmtree(backup, ignore_errors=True)


class SelfUpdateState:
    """JSON state used to back off failed releases and guard crash loops."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.data: Dict[str, Any] = {}
        self.load()

    def load(self) -> None:
        try:
            if self.path.is_file():
                value = json.loads(self.path.read_text(encoding="utf-8"))
                self.data = value if isinstance(value, dict) else {}
            else:
                self.data = {}
        except (OSError, ValueError):
            self.data = {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex[:8]}.tmp")
        temporary.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        temporary.replace(self.path)

    def attempted(self, version: str) -> bool:
        return version in (self.data.get("attempted_versions") or {})

    def mark_attempted(self, version: str) -> None:
        self.data.setdefault("attempted_versions", {})[version] = now_ms()
        self.save()

    def install_marker(self) -> Optional[dict]:
        marker = self.data.get("install")
        return marker if isinstance(marker, dict) else None

    def set_install(self, version: str, backup: str) -> None:
        self.data["install"] = {
            "version": version,
            "backup": str(backup),
            "boots": 0,
            "installed_at": now_ms(),
        }
        self.save()

    def clear_install(self) -> None:
        self.data.pop("install", None)
        self.save()

    def mark_boot(self) -> Optional[dict]:
        marker = self.install_marker()
        if marker is None:
            return None
        marker["boots"] = int(marker.get("boots") or 0) + 1
        marker["last_boot_at"] = now_ms()
        self.data["install"] = marker
        self.save()
        return marker


class SelfUpdater:
    """Replace the control program with a verified, optionally packaged release."""

    def __init__(self, state: SelfUpdateState, program_path: Optional[Path] = None):
        self.state = state
        self.program_path = (program_path or _program_path()).resolve()

    def should_apply(self, item: dict) -> bool:
        version = str(item.get("version") or "")
        if not version or version_key(version) <= version_key(APP_VERSION):
            return False
        return not self.state.attempted(version)

    def extract(self, archive_path: Path) -> Path:
        """Extract and verify a control package into a staging directory."""
        destination = Path(tempfile.mkdtemp(prefix=".ez-pull-stage-", dir=str(self.program_path.parent)))
        try:
            with tarfile.open(archive_path, "r:*") as archive:
                safe_extract(archive, destination)
            program_name = next((name for name in PROGRAM_FILENAMES if (destination / name).is_file()), "")
            if not program_name:
                raise RuntimeError("control package missing ez_pull.py or ez-pull binary")
            package_name = next((name for name in PACKAGE_DIR_NAMES if (destination / name).is_dir()), "")
            if package_name and not (destination / package_name / "__init__.py").is_file():
                raise RuntimeError(f"control package {package_name}/ directory is missing __init__.py")
            checksums = destination / "checksums.sha256"
            if checksums.is_file():
                for line in checksums.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    match = re.match(r"^([0-9a-fA-F]{64})\s+[* ](.+)$", line)
                    if not match:
                        raise RuntimeError(f"invalid checksum line: {line}")
                    expected, relative = match.groups()
                    relative = relative.strip()
                    target = (destination / relative).resolve()
                    if os.path.commonpath([str(destination.resolve()), str(target)]) != str(destination.resolve()):
                        raise RuntimeError(f"unsafe checksum path: {relative}")
                    if not target.is_file():
                        raise RuntimeError(f"checksum target missing: {relative}")
                    digest = hashlib.sha256(target.read_bytes()).hexdigest()
                    if digest.lower() != expected.lower():
                        raise RuntimeError(f"control package checksum mismatch: {relative}")
            self._compile_check(destination, program_name)
            return destination
        except Exception:
            shutil.rmtree(destination, ignore_errors=True)
            raise

    @staticmethod
    def _compile_check(directory: Path, program_name: str = CONTROL_PROGRAM_FILENAME) -> None:
        program = directory / program_name
        if program_name.endswith(".py"):
            result = subprocess.run(
                [sys.executable, "-m", "compileall", "-q", str(directory)],
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip() or "control program failed to compile")
            return
        if not program.is_file():
            raise RuntimeError(f"control binary missing: {program_name}")
        try:
            os.chmod(program, 0o755)
        except OSError as exc:
            raise RuntimeError(f"control binary is not executable: {exc}") from exc
        if not os.access(program, os.X_OK):
            raise RuntimeError("control binary is not executable")

    def install(self, stage: Path) -> Path:
        """Back up the current program/package and install the staged release."""
        stage = Path(stage).resolve()
        root = self.program_path.parent
        new_program = next((stage / name for name in PROGRAM_FILENAMES if (stage / name).is_file()), stage / CONTROL_PROGRAM_FILENAME)
        # A running Python shim cannot be replaced in place by a native binary
        # (or vice versa) because the systemd unit still points at the old
        # filename/interpreter. The initial switch must use install.sh.
        if (self.program_path.suffix == ".py") != (new_program.suffix == ".py"):
            raise RuntimeError(
                "control package type differs from the installed program; "
                "run install.sh once to switch between Python and compiled binary"
            )
        new_package = next((stage / name for name in PACKAGE_DIR_NAMES if (stage / name).is_dir()), stage / PACKAGE_DIR_NAME)
        package_name = new_package.name
        backup = root / (
            f"ez_pull.bak.{time.strftime('%Y%m%d%H%M%S')}.{uuid.uuid4().hex[:6]}"
        )
        backup.mkdir(parents=True, exist_ok=False)
        if self.program_path.exists():
            os.replace(self.program_path, backup / self.program_path.name)
        for name in PACKAGE_DIR_NAMES:
            if (root / name).is_dir():
                os.replace(root / name, backup / name)
        try:
            os.replace(new_program, self.program_path)
            os.chmod(self.program_path, 0o755)
            if new_package.is_dir():
                os.replace(new_package, root / package_name)
        except Exception:
            _restore_backup_dir(backup, self.program_path)
            raise
        return backup

    def update(self, archive_path: Path, version: str) -> dict:
        """Install a control release and re-exec; roll back on failure."""
        stage: Optional[Path] = None
        backup: Optional[Path] = None
        try:
            stage = self.extract(Path(archive_path))
            backup = self.install(stage)
            self.state.set_install(version, str(backup))
            self.state.mark_attempted(version)
            _re_exec()
            return {"status": "RESTARTING", "version": version}
        except Exception as exc:
            if backup is not None and backup.exists():
                try:
                    _restore_backup_dir(backup, self.program_path)
                except OSError:
                    LOG.exception("failed to restore control program backup")
            self.state.mark_attempted(version)
            raise RuntimeError(f"control self-update failed: {exc}") from exc
        finally:
            if stage is not None:
                shutil.rmtree(stage, ignore_errors=True)


def handle_self_update_startup(state: SelfUpdateState, program_path: Optional[Path] = None) -> str:
    """Roll back a control release that crashed during its startup grace window."""
    marker = state.install_marker()
    if marker is None:
        return "none"
    installed_at = int(marker.get("installed_at") or 0)
    if now_ms() - installed_at > SELF_UPDATE_GRACE_SECONDS * 1000:
        state.clear_install()
        return "stale-cleared"
    marker = state.mark_boot()
    if marker is None or int(marker.get("boots") or 0) <= 1:
        return "started"
    backup = Path(str(marker.get("backup") or ""))
    current = (program_path or _program_path()).resolve()
    if backup.is_dir():
        _restore_backup_dir(backup, current)
        LOG.warning("rolled back control program to %s after a failed start", backup)
    elif backup.is_file():
        os.replace(backup, current)
        os.chmod(current, 0o755)
        LOG.warning("rolled back control program to %s after a failed start", backup)
    state.clear_install()
    _re_exec()
    return "rolled_back"


def _commit_self_update_after_grace(state: SelfUpdateState) -> None:
    time.sleep(SELF_UPDATE_GRACE_SECONDS)
    marker = state.install_marker()
    if marker is not None and int(marker.get("boots") or 0) == 1:
        state.clear_install()
        LOG.info("control self-update committed after startup grace")


