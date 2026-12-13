from __future__ import annotations

import os
from pathlib import Path


class PackageStorage:
    kind = "local"


class LocalPackageStorage(PackageStorage):
    kind = "local"

    def __init__(self, root: str) -> None:
        self.root = Path(root).resolve()

    def _path(self, relative: str) -> Path:
        candidate = (self.root / relative.replace("\\", "/")).resolve()
        try:
            if os.path.commonpath([str(self.root), str(candidate)]) != str(self.root):
                raise ValueError("package path is outside download root")
        except ValueError:
            raise ValueError("package path is outside download root")
        return candidate

    def health(self) -> tuple[bool, str]:
        self.root.mkdir(parents=True, exist_ok=True)
        return os.access(self.root, os.W_OK), str(self.root)

    def exists(self, relative: str) -> bool:
        return self._path(relative).is_file()

    def save_temp(self, source: Path, relative: str) -> None:
        target = self._path(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        source.replace(target)

    def delete(self, relative: str) -> None:
        self._path(relative).unlink(missing_ok=True)

    def delete_dir(self, relative: str) -> None:
        directory = self._path(relative)
        try:
            directory.rmdir()
        except OSError:
            pass


def build_package_storage(files_root: str) -> PackageStorage:
    """Package and static download storage is always local."""
    return LocalPackageStorage(files_root)
