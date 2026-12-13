from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "package-manifest.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("package_manifest_tool", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_package(directory: Path, checksums: str = "") -> Path:
    package_dir = directory / "pkg"
    package_dir.mkdir()
    (package_dir / "manifest.yaml").write_text(
        "app: demo\nversion: 1.0.0\narch: amd64\n", encoding="utf-8")
    (package_dir / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (package_dir / "artifact.bin").write_bytes(b"artifact")
    if checksums:
        (package_dir / "checksums.sha256").write_text(checksums, encoding="utf-8")
    package = directory / "demo-1.0.0.tar.gz"
    with tarfile.open(package, "w:gz") as archive:
        for path in sorted(package_dir.iterdir()):
            archive.add(path, arcname=path.name)
    return package


def _run(module, *args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = module.main(list(args))
    return code, out.getvalue(), err.getvalue()


class PackageManifestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.module = _load_script()

    def test_inspect_reports_manifest_values(self):
        package = _make_package(self.directory)
        code, out, _ = _run(self.module, "--package", str(package), "--json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["manifest"], {"app": "demo", "version": "1.0.0", "arch": "amd64"})

    def test_hash_and_fix_adds_value_and_rewrites_checksums(self):
        package = _make_package(
            self.directory,
            checksums=f"{hashlib.sha256(b'artifact').hexdigest()}  artifact.bin\n",
        )
        source = self.directory / "source.bin"
        source.write_bytes(b"source material")
        expected = _sha256(source)
        code, out, err = _run(
            self.module, "--package", str(package), "--hash", f"artifact_sha256={source}", "--fix", "--verify", "--json")
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["updated"])
        with tarfile.open(package, "r:*") as archive:
            manifest = archive.extractfile("manifest.yaml").read().decode()
            checksums = archive.extractfile("checksums.sha256").read().decode()
        self.assertIn(f"artifact_sha256: {expected}", manifest)
        self.assertIn(hashlib.sha256(b"artifact").hexdigest(), checksums)
        self.assertEqual(_run(self.module, "--package", str(package), "--verify")[0], 0)

    def test_require_missing_field_fails_without_fix(self):
        package = _make_package(self.directory)
        code, _, err = _run(self.module, "--package", str(package), "--require", "channel")
        self.assertEqual(code, 2)
        self.assertIn("missing", err + "missing")

    def test_verify_detects_checksum_mismatch(self):
        package = _make_package(
            self.directory,
            checksums=f"{'0' * 64}  compose.yaml\n",
        )
        code, _, err = _run(self.module, "--package", str(package), "--verify")
        self.assertEqual(code, 2)
        self.assertIn("checksum mismatch", err)

    def test_set_updates_existing_field(self):
        package = _make_package(self.directory)
        code, _, err = _run(self.module, "--package", str(package), "--set", "version=2.0.0", "--fix")
        self.assertEqual(code, 0, err)
        with tarfile.open(package, "r:*") as archive:
            manifest = archive.extractfile("manifest.yaml").read().decode()
        self.assertIn("version: 2.0.0", manifest)
        self.assertNotIn("version: 1.0.0", manifest)


if __name__ == "__main__":
    unittest.main()
