from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ez_pull.self_update import SelfUpdater, SelfUpdateState


ROOT = Path(__file__).resolve().parents[1]
BUILDER = ROOT / "scripts" / "build-ez-pull-package.py"


class BinaryPackageTests(unittest.TestCase):
    def _build_package(self, root: Path, binary: Path) -> Path:
        output = root / "pkg"
        subprocess.run(
            [
                sys.executable,
                str(BUILDER),
                "--binary",
                str(binary),
                "--arch",
                "arm64",
                "--output",
                str(output),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        return next(output.glob("*.tar"))

    def test_compiled_binary_package_is_extractable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / "ez-pull"
            binary.write_text("#!/bin/sh\necho ez-pull\n", encoding="utf-8")
            os.chmod(binary, 0o755)
            package = self._build_package(root, binary)
            updater = SelfUpdater(
                SelfUpdateState(root / "self-update.json"),
                program_path=root / "ez-pull",
            )
            stage = updater.extract(package)
            installed = stage / "ez-pull"
            self.assertTrue(installed.is_file())
            self.assertTrue(os.access(installed, os.X_OK))

    def test_binary_package_does_not_replace_python_install_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / "ez-pull"
            binary.write_text("#!/bin/sh\necho ez-pull\n", encoding="utf-8")
            os.chmod(binary, 0o755)
            package = self._build_package(root, binary)
            python_program = root / "ez_pull.py"
            python_program.write_text("print('python')\n", encoding="utf-8")
            updater = SelfUpdater(
                SelfUpdateState(root / "self-update.json"),
                program_path=python_program,
            )
            stage = updater.extract(package)
            with self.assertRaisesRegex(RuntimeError, "type differs"):
                updater.install(stage)


if __name__ == "__main__":
    unittest.main()
