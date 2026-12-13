from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

from .constants import LOG, RETAINED_RELEASES
from .package_io import safe_extract, validate_extracted_package
from .util import version_key

def _compose_image_names(compose_path: Path) -> set[str]:
    names: set[str] = set()
    try:
        if not compose_path.is_file():
            return names
        for line in compose_path.read_text(encoding="utf-8").splitlines():
            match = re.match(r'^\s*image\s*:\s*["\']?([^"\'\s#]+)', line)
            if match:
                names.add(match.group(1).strip())
    except OSError:
        pass
    return names


class ComposeRunner:
    def __init__(self, compose_bin: str = "docker compose"):
        self.compose_bin = compose_bin.split()

    def run(self, args: list[str], cwd: Path, timeout: int = 120) -> subprocess.CompletedProcess:
        return subprocess.run(self.compose_bin + args, cwd=str(cwd), text=True, capture_output=True, timeout=timeout, check=False)


class DeploymentManager:
    def __init__(self, root: str, runner: Optional[ComposeRunner] = None, health_timeout: int = 120):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.releases = self.root / "releases"
        self.releases.mkdir(exist_ok=True)
        self.current = self.root / "current"
        self.runner = runner or ComposeRunner()
        self.health_timeout = health_timeout
        self.project_name = "ez-pull-" + hashlib.sha256(str(self.root.resolve()).encode()).hexdigest()[:12]
        self._lock = threading.Lock()

    def _compose_args(self, compose: Path, *args: str) -> list[str]:
        return ["-p", self.project_name, "-f", str(compose), *args]

    def deploy(self, package_path: str, version: str, config: Optional[dict] = None) -> dict:
        if not self._lock.acquire(blocking=False):
            return {"status": "BUSY", "version": version}
        acquired = True
        stage = self.releases / f".staging-{version}-{uuid.uuid4().hex[:8]}"
        target = self.releases / version
        previous = self._read_current()
        compose: Optional[Path] = None
        try:
            stage.mkdir(parents=True)
            with tarfile.open(package_path, "r:*") as archive:
                safe_extract(archive, stage)
            validate_extracted_package(stage)
            if config:
                (stage / "runtime-config.json").write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
            compose = stage / "compose.yaml"
            if not compose.exists():
                raise RuntimeError("package missing compose.yaml")
            # Images are imported before Compose starts. A package may omit images
            # when the host already has them (useful for development).
            for image in stage.glob("images/*/*.tar"):
                subprocess.run(["docker", "load", "-i", str(image)], check=True, capture_output=True, text=True)
            if previous:
                prev_dir = self.root / previous
                prev_compose = prev_dir / "compose.yaml"
                if prev_dir.is_dir() and prev_compose.is_file():
                    down_result = self.runner.run(self._compose_args(prev_compose, "down", "--remove-orphans"), prev_dir, timeout=60)
                    if down_result.returncode != 0:
                        LOG.warning("compose down previous failed: %s", (down_result.stderr or "").strip())
            result = self.runner.run(self._compose_args(compose, "up", "-d"), stage)
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip() or "compose up failed")
            deadline = time.time() + self.health_timeout
            while time.time() < deadline:
                ps = self.runner.run(self._compose_args(compose, "ps", "--format", "json"), stage, timeout=30)
                if ps.returncode == 0 and self._healthy(ps.stdout):
                    break
                time.sleep(2)
            else:
                raise RuntimeError("health check timeout")
            if target.exists():
                shutil.rmtree(target)
            stage.rename(target)
            self._set_current(target)
            return {"status": "ACTIVE", "version": version, "previous": previous}
        except Exception as exc:
            LOG.warning("deployment %s failed: %s", version, exc)
            try:
                if stage.exists():
                    if compose and compose.exists():
                        self.runner.run(self._compose_args(compose, "down", "--remove-orphans"), compose.parent, timeout=30)
                    shutil.rmtree(stage)
                if previous:
                    prev_dir = self.root / previous
                    if prev_dir.exists():
                        prev_compose = prev_dir / "compose.yaml"
                        self.runner.run(self._compose_args(prev_compose, "up", "-d"), prev_dir)
                return {"status": "ROLLED_BACK" if previous else "FAILED", "version": version, "error": str(exc), "previous": previous}
            finally:
                if acquired:
                    self._lock.release()
                    acquired = False
        finally:
            if acquired:
                self._lock.release()

    @staticmethod
    def _healthy(output: str) -> bool:
        if not output.strip():
            return False
        try:
            value = json.loads(output)
            rows = value if isinstance(value, list) else [value]
            return bool(rows) and all(str(row.get("Health", row.get("State", ""))).lower() in {"healthy", "running"} for row in rows if isinstance(row, dict))
        except json.JSONDecodeError:
            return "healthy" in output.lower() or "running" in output.lower()

    def _read_current(self) -> Optional[str]:
        pointer = self.root / "current.txt"
        if self.current.is_symlink():
            return str(Path(os.readlink(self.current)).resolve())
        if pointer.exists():
            return str((self.root / pointer.read_text(encoding="utf-8").strip()).resolve())
        return None

    def _set_current(self, target: Path) -> None:
        try:
            tmp_link = self.root / f".current-{uuid.uuid4().hex[:8]}"
            tmp_link.symlink_to(target, target_is_directory=True)
            tmp_link.replace(self.current)
            (self.root / "current.txt").unlink(missing_ok=True)
        except (OSError, NotImplementedError):
            (self.root / "current.txt").write_text(str(target.relative_to(self.root)), encoding="utf-8")

    def stop_active(self) -> dict:
        """Stop the active release containers without removing them."""
        if not self._lock.acquire(blocking=False):
            return {"status": "BUSY"}
        try:
            previous = self._read_current()
            if not previous:
                return {"status": "NO_ACTIVE"}
            active_dir = self.root / previous
            compose = active_dir / "compose.yaml"
            version = Path(previous).name
            if not compose.is_file():
                return {"status": "NO_ACTIVE", "version": version}
            result = self.runner.run(self._compose_args(compose, "stop"), active_dir, timeout=60)
            if result.returncode != 0:
                return {"status": "FAILED", "version": version, "error": (result.stderr or "").strip()[:800]}
            return {"status": "STOPPED", "version": version}
        except Exception as exc:
            return {"status": "FAILED", "error": str(exc)[:800]}
        finally:
            self._lock.release()

    def up_active(self) -> dict:
        """Start or repair the active release containers."""
        if not self._lock.acquire(blocking=False):
            return {"status": "BUSY"}
        try:
            previous = self._read_current()
            if not previous:
                return {"status": "NO_ACTIVE"}
            active_dir = self.root / previous
            compose = active_dir / "compose.yaml"
            if not compose.is_file():
                return {"status": "NO_ACTIVE"}
            version = Path(previous).name
            result = self.runner.run(self._compose_args(compose, "up", "-d"), active_dir, timeout=120)
            if result.returncode != 0:
                return {"status": "FAILED", "version": version, "error": (result.stderr or "").strip()[:800]}
            deadline = time.time() + self.health_timeout
            while time.time() < deadline:
                ps = self.runner.run(self._compose_args(compose, "ps", "--format", "json"), active_dir, timeout=30)
                if ps.returncode == 0 and self._healthy(ps.stdout):
                    return {"status": "UP", "version": version}
                time.sleep(2)
            return {"status": "UNHEALTHY", "version": version}
        except Exception as exc:
            return {"status": "FAILED", "error": str(exc)[:800]}
        finally:
            self._lock.release()

    def status_active(self) -> dict:
        """Return the active release version and whether its containers are healthy."""
        if not self._lock.acquire(blocking=False):
            return {"status": "BUSY"}
        try:
            previous = self._read_current()
            if not previous:
                return {"status": "NO_ACTIVE"}
            active_dir = self.root / previous
            compose = active_dir / "compose.yaml"
            version = Path(previous).name
            if not compose.is_file():
                return {"status": "NO_ACTIVE", "version": version}
            ps = self.runner.run(self._compose_args(compose, "ps", "--format", "json"), active_dir, timeout=30)
            healthy = ps.returncode == 0 and self._healthy(ps.stdout)
            return {
                "status": "UP" if healthy else "DOWN",
                "version": version,
                "compose_ps": (ps.stdout or "").strip()[:8000],
            }
        except Exception as exc:
            return {"status": "FAILED", "error": str(exc)[:800]}
        finally:
            self._lock.release()

    def prune_releases(self) -> dict:
        """Remove old release directories and their images beyond the active plus two historical versions."""
        if not self._lock.acquire(blocking=False):
            return {"skipped": True}
        try:
            current = self._read_current()
            current_version = Path(current).name if current else None
            entries = [path for path in self.releases.iterdir() if path.is_dir() and not path.name.startswith(".")]
            versions = {path.name: path for path in entries}
            ordered = sorted(versions, key=version_key, reverse=True)

            keep: set[str] = set()
            if current_version in versions:
                keep.add(current_version)
            for version in ordered:
                if len(keep) >= RETAINED_RELEASES:
                    break
                keep.add(version)

            kept_images: set[str] = set()
            for version in keep:
                kept_images |= _compose_image_names(versions[version] / "compose.yaml")

            removed: list[str] = []
            for version in ordered:
                if version in keep:
                    continue
                target = versions[version]
                for image in sorted(_compose_image_names(target / "compose.yaml") - kept_images):
                    try:
                        subprocess.run(["docker", "rmi", image], capture_output=True, text=True, check=False)
                    except OSError as exc:
                        LOG.warning("docker rmi failed image=%s: %s", image, exc)
                try:
                    shutil.rmtree(target)
                    removed.append(version)
                    LOG.info("pruned edge release %s", version)
                except OSError as exc:
                    LOG.warning("edge release prune failed %s: %s", version, exc)
            return {"removed": removed, "kept": sorted(keep, key=version_key)}
        finally:
            self._lock.release()



