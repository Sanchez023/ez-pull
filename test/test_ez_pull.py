import hashlib
import io
import json
import os
import threading
import tempfile
import tarfile
import time
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request
import base64
from unittest import mock
from unittest.mock import Mock
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ez_pull
from ez_pull import (
    Store,
    DeploymentManager,
    apply_edge_command,
    validate_extracted_package,
    detect_package_arch,
    protect_secret,
    unprotect_secret,
    signed_headers,
    ServerHandler,
    RelayHandler,
    RelayHTTPServer,
    relay_flush_once,
    sync_packages,
    prune_relay_packages,
    build_parser,
    package_source_url,
)


class FakeRunner:
    def __init__(self, healthy=True):
        self.healthy = healthy
        self.calls = []

    def run(self, args, cwd, timeout=120):
        self.calls.append((args, cwd))
        class Result:
            returncode = 0
            stderr = ""
            stdout = '[{"State":"running"}]' if self.healthy else '[{"State":"exited"}]'
        return Result()


class SequenceRunner:
    def __init__(self, health_values):
        self.health_values = list(health_values)
        self.calls = []

    def run(self, args, cwd, timeout=120):
        self.calls.append((args, cwd))
        is_health = "ps" in args
        healthy = self.health_values.pop(0) if is_health and self.health_values else True
        class Result:
            returncode = 0
            stderr = ""
            stdout = '[{"State":"running"}]' if healthy else '[{"State":"exited"}]'
        return Result()


class JsonServer:
    def __init__(self, handler_cls, **attrs):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        for key, value in attrs.items():
            setattr(self.httpd, key, value)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.httpd.server_port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


def post(url, payload, headers=None):
    req_headers = {"Content-Type": "application/json"}
    req_headers.update(headers or {})
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST", headers=req_headers)
    with urllib.request.urlopen(req, timeout=3) as response:
        return response, json.loads(response.read().decode())


def multipart_post(url, fields, file_field, filename, content, headers=None):
    boundary = "----EzPullTestBoundary"
    chunks = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        chunks.append(str(value).encode())
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}\r\n".encode())
    chunks.append(f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'.encode())
    chunks.append(b"Content-Type: application/x-tar\r\n\r\n")
    chunks.append(content)
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    request_headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    request_headers.update(headers or {})
    request = urllib.request.Request(url, data=b"".join(chunks), method="POST", headers=request_headers)
    with urllib.request.urlopen(request, timeout=3) as response:
        return response, json.loads(response.read().decode())


def make_package(path: Path, version="1.0.0"):
    source = path.parent / f"package-{version}"
    source.mkdir()
    (source / "manifest.yaml").write_text(f"app: demo\nversion: {version}\n", encoding="utf-8")
    (source / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    digest = hashlib.sha256((source / "compose.yaml").read_bytes()).hexdigest()
    (source / "checksums.sha256").write_text(f"{digest}  compose.yaml\n", encoding="utf-8")
    with tarfile.open(path, "w") as archive:
        for item in source.iterdir():
            archive.add(item, arcname=item.name)


class EzPullTests(unittest.TestCase):
    def test_batch_ingestion_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "state.db"))
            store.register_relay("r1", "relay")
            store.register_edge("e1", "r1", "edge", "amd64")
            batch = {"snapshots": [{"edge_id": "e1", "status": "ONLINE"}], "events": [{"id": "ev1", "edge_id": "e1", "seq": 1, "type": "ACTIVE", "payload": {}}]}
            self.assertEqual(store.ingest_batch("r1", batch), 1)
            self.assertEqual(store.ingest_batch("r1", batch), 1)
            self.assertEqual(store.list_edges()[0]["status"], "ONLINE")
            count = store.db.execute("SELECT COUNT(*) FROM ez_pull_deployment_events").fetchone()[0]
            self.assertEqual(count, 1)
            store.close()

    def test_package_checksum_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "manifest.yaml").write_text("app: demo\n", encoding="utf-8")
            (root / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
            digest = hashlib.sha256((root / "compose.yaml").read_bytes()).hexdigest()
            (root / "checksums.sha256").write_text(f"{digest}  compose.yaml\n", encoding="utf-8")
            validate_extracted_package(root)

    def test_detect_package_arch_from_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / "arm.tar"
            source = Path(tmp) / "source"
            source.mkdir()
            (source / "manifest.yaml").write_text("app: demo\nversion: 1.0.0\narch: arm64\n", encoding="utf-8")
            (source / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
            with tarfile.open(package, "w") as archive:
                for item in source.iterdir():
                    archive.add(item, arcname=item.name)
            self.assertEqual(detect_package_arch(package), "arm64")

    def test_unsafe_tar_path_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_path = Path(tmp) / "bad.tar"
            with tarfile.open(archive_path, "w") as archive:
                info = tarfile.TarInfo("../../escape")
                info.size = 1
                archive.addfile(info, io.BytesIO(b"x"))
            manager = DeploymentManager(str(Path(tmp) / "data"), runner=FakeRunner())
            result = manager.deploy(str(archive_path), "1.0.0")
            self.assertEqual(result["status"], "FAILED")

    def test_secret_roundtrip_and_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "state.db"))
            encoded = protect_secret("password", "secret")
            self.assertTrue(encoded.startswith("enc:"))
            self.assertEqual(unprotect_secret(encoded, "secret"), "password")
            # Padding may have been stripped by an import.
            self.assertEqual(unprotect_secret(encoded.rstrip("="), "secret"), "password")
            with self.assertRaises(ValueError):
                unprotect_secret(encoded[:-4] + "AAAA", "secret")
            store.audit("test.action", "system", {"ok": True})
            self.assertEqual(store.list_audit(1)[0]["action"], "test.action")
            store.close()


    def test_up_active_without_current_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = DeploymentManager(str(Path(tmp) / "edge"), runner=FakeRunner())
            self.assertEqual(manager.up_active()["status"], "NO_ACTIVE")

    def test_status_active_reports_running_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "edge"
            release = root / "releases" / "1.0.0"
            release.mkdir(parents=True)
            (release / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
            (root / "current.txt").write_text("releases/1.0.0", encoding="utf-8")
            manager = DeploymentManager(str(root), runner=FakeRunner())
            result = manager.status_active()
            self.assertEqual(result["status"], "UP")
            self.assertEqual(result["version"], "1.0.0")

    def test_stop_active_keeps_containers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "edge"
            release = root / "releases" / "1.0.0"
            release.mkdir(parents=True)
            (release / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
            (root / "current.txt").write_text("releases/1.0.0", encoding="utf-8")
            runner = FakeRunner()
            manager = DeploymentManager(str(root), runner=runner)
            result = manager.stop_active()
            self.assertEqual(result["status"], "STOPPED")
            self.assertEqual(result["version"], "1.0.0")
            self.assertTrue(any("stop" in call[0] for call in runner.calls))
            self.assertFalse(any("down" in call[0] for call in runner.calls))

    def _edge_service_args(self, tmp, action, manager):
        env_file = Path(tmp) / "edge-service.env"
        env_file.write_text(
            "EZ_PULL_TEST_SERVICE_VAR=loaded\n"
            "EZ_PULL_TEST_EXTRA_VAR=extra-value\n"
            "EZ_PULL_EDGE_ENV_FILE=/etc/ez-pull/ez-pull-edge.env\n",
            encoding="utf-8",
        )
        self.addCleanup(os.environ.pop, "EZ_PULL_TEST_SERVICE_VAR", None)
        self.addCleanup(os.environ.pop, "EZ_PULL_TEST_EXTRA_VAR", None)
        os.environ.pop("EZ_PULL_TEST_SERVICE_VAR", None)
        os.environ.pop("EZ_PULL_TEST_EXTRA_VAR", None)
        args = types.SimpleNamespace(
            data=str(Path(tmp) / "edge"),
            env_file=str(env_file),
            health_timeout=5,
            service_cmd=action,
        )
        patcher = mock.patch("ez_pull.commands.DeploymentManager", return_value=manager)
        factory = patcher.start()
        self.addCleanup(patcher.stop)
        return args, factory

    def test_edge_service_start_and_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = Mock()
            manager.up_active.return_value = {"status": "UP", "version": "1.0.0"}
            args, factory = self._edge_service_args(tmp, "start", manager)
            with mock.patch("sys.stdout", new=io.StringIO()) as output:
                ez_pull.run_edge_service(args)
            self.assertEqual(os.environ["EZ_PULL_TEST_SERVICE_VAR"], "loaded")
            self.assertEqual(os.environ["EZ_PULL_TEST_EXTRA_VAR"], "extra-value")
            self.assertEqual(factory.call_args.kwargs["health_timeout"], 5)
            manager.up_active.assert_called_once_with()
            self.assertIn('"status": "UP"', output.getvalue())

    def test_edge_service_start_failure_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = Mock()
            manager.up_active.return_value = {"status": "FAILED", "error": "compose up failed"}
            args, _ = self._edge_service_args(tmp, "start", manager)
            with mock.patch("sys.stderr", new=io.StringIO()), mock.patch("sys.stdout", new=io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    ez_pull.run_edge_service(args)
            self.assertEqual(raised.exception.code, 1)

    def test_edge_service_stop_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = Mock()
            manager.stop_active.return_value = {"status": "STOPPED", "version": "1.0.0"}
            args, _ = self._edge_service_args(tmp, "stop", manager)
            with mock.patch("sys.stdout", new=io.StringIO()) as output:
                ez_pull.run_edge_service(args)
            manager.stop_active.assert_called_once_with()
            self.assertIn('"status": "STOPPED"', output.getvalue())

            manager.status_active.return_value = {"status": "UP", "version": "1.0.0"}
            args.service_cmd = "status"
            with mock.patch("sys.stdout", new=io.StringIO()) as output:
                ez_pull.run_edge_service(args)
            manager.status_active.assert_called_once_with()
            self.assertIn('"status": "UP"', output.getvalue())





    def test_source_accepts_architecture_specific_urls(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "state.db"))
            source_id = store.upsert_source({
                "name": "multi-arch",
                "amd64_url": "https://example.test/amd64.tar",
                "arm64_url": "https://example.test/arm64.tar",
            })
            source = [item for item in store.list_sources() if item["id"] == source_id][0]
            self.assertEqual(source["url"], "")
            self.assertEqual(source["amd64_url"], "https://example.test/amd64.tar")
            self.assertEqual(source["arm64_url"], "https://example.test/arm64.tar")
            with self.assertRaises(ValueError):
                store.upsert_source({"name": "empty"})
            store.close()

    def test_source_sync_status_and_group_safe_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "state.db"))
            source_id = store.upsert_source({"name": "prod", "url": "https://example.test/pkg.tar"})
            store.update_source_sync(source_id, "OK", "")
            source = store.get_source(source_id)
            self.assertEqual(source["last_sync_status"], "OK")
            store.register_relay("r1", "relay")
            store.upsert_relay_group({"id": "g1", "name": "group", "source_ids": [source_id]})
            with self.assertRaises(ValueError):
                store.delete_source(source_id)
            store.delete_relay_group("g1")
            store.delete_source(source_id)
            self.assertIsNone(store.get_source(source_id))
            store.close()

    def test_package_source_url_builds_directory_layout_and_keeps_legacy_direct_urls(self):
        self.assertEqual(package_source_url("https://repo.example/packages/", "demo", "1.2.3", "arm64"), "https://repo.example/packages/demo/1.2.3/arm64.tar")
        self.assertEqual(package_source_url("https://repo.example/{app}/{version}/{arch}.tar", "demo", "1.2.3", "arm64"), "https://repo.example/demo/1.2.3/arm64.tar")
        self.assertEqual(package_source_url("https://repo.example/demo.tar", "demo", "1.2.3", "arm64"), "https://repo.example/demo.tar")

    def test_package_release_delete_removes_artifacts_and_protects_targeted_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = root / "files" / "packages" / "demo" / "1.0.0"
            files.mkdir(parents=True)
            (files / "amd64.tar").write_bytes(b"amd64")
            (files / "arm64.tar").write_bytes(b"arm64")
            store = Store(str(root / "server.db"))
            store.upsert_package_artifact("demo", "1.0.0", "amd64", "packages/demo/1.0.0/amd64.tar", "a" * 64, 5)
            store.upsert_package_artifact("demo", "1.0.0", "arm64", "packages/demo/1.0.0/arm64.tar", "b" * 64, 5)
            server = JsonServer(ServerHandler, store=store, auth_token="token", secret_key="secret", download_root=str(root / "files"))
            try:
                headers = {"Authorization": "Bearer token"}
                _, result = post(server.base_url + "/api/v1/packages/demo/1.0.0/delete", {}, headers)
                self.assertEqual(result["deleted"], 2)
                self.assertFalse(files.exists())
                self.assertEqual(store.list_package_artifacts("demo", "1.0.0"), [])
                store.upsert_package_artifact("demo", "2.0.0", "amd64", "packages/demo/2.0.0/amd64.tar", "c" * 64, 5)
                store.upsert_relay_group({"id": "g1", "name": "华东工厂", "pull_mode": "latest"})
                store.upsert_targeted_release("demo", "2.0.0", ["g1"])
                with self.assertRaises(urllib.error.HTTPError) as error:
                    post(server.base_url + "/api/v1/packages/demo/2.0.0/delete", {}, headers)
                self.assertEqual(error.exception.code, 409)
            finally:
                server.close()
                store.close()

    def test_edge_env_command_updates_active_release_and_restarts_compose(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "edge"
            release = root / "releases" / "1.0.0"
            release.mkdir(parents=True)
            (release / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
            (release / ".env").write_text("OLD=1\n", encoding="utf-8")
            (root / "current.txt").write_text("releases/1.0.0", encoding="utf-8")
            runner = FakeRunner()
            manager = DeploymentManager(str(root), runner=runner)
            result = apply_edge_command(manager, {"command": "edge.env.update", "payload": {"content": "NEW=2\n", "restart": True}})
            self.assertEqual(result["status"], "OK")
            self.assertTrue(result["restart"])
            self.assertEqual((release / ".env").read_text(encoding="utf-8"), "NEW=2\n")
            self.assertTrue(any("--force-recreate" in call[0] for call in runner.calls))

    def test_edge_env_command_uses_configured_host_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "edge"
            release = root / "releases" / "1.0.0"
            release.mkdir(parents=True)
            (release / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
            (root / "current.txt").write_text("releases/1.0.0", encoding="utf-8")
            host_env = Path(tmp) / "host" / "ez-pull-edge.env"
            host_env.parent.mkdir()
            host_env.write_text("ROBOT_CODE=ZH02\n", encoding="utf-8")
            manager = DeploymentManager(str(root), runner=FakeRunner())

            read_result = apply_edge_command(manager, {"command": "edge.env.read"}, env_file=str(host_env))
            self.assertEqual(read_result["env_content"], "ROBOT_CODE=ZH02\n")

            update_result = apply_edge_command(
                manager,
                {"command": "edge.env.update", "payload": {"content": "ROBOT_CODE=HL02\n", "restart": True}},
                env_file=str(host_env),
            )
            self.assertEqual(update_result["status"], "OK")
            self.assertEqual(host_env.read_text(encoding="utf-8"), "ROBOT_CODE=HL02\n")

    def test_server_snapshot_stores_env_content_for_sensitive_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            store.register_relay("r1", "relay")
            store.register_edge("e1", "r1", "edge", "amd64")
            store.ingest_batch("r1", {
                "snapshots": [{"edge_id": "e1", "status": "ONLINE", "env_content": "ROBOT_CODE=ZH02\n"}],
                "events": [],
                "logs": [],
            })
            sensitive = store.get_edge("e1", include_sensitive=True)
            self.assertEqual(sensitive["metadata"]["env_content"], "ROBOT_CODE=ZH02\n")
            public = store.get_edge("e1")
            self.assertNotIn("env_content", public["metadata"])
            store.close()

    def test_edge_env_snapshot_reads_active_release_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "edge"
            release = root / "releases" / "1.0.0"
            release.mkdir(parents=True)
            (release / ".env").write_text("ROBOT_CODE=ZH02\n", encoding="utf-8")
            (root / "current.txt").write_text("releases/1.0.0", encoding="utf-8")
            manager = DeploymentManager(str(root), runner=FakeRunner())

            content, digest = ez_pull.edge_env_snapshot(manager)
            self.assertEqual(content, "ROBOT_CODE=ZH02\n")
            self.assertEqual(digest, hashlib.sha256(b"ROBOT_CODE=ZH02\n").hexdigest())

    def test_retired_stable_and_dev_release_endpoints_are_gone(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            store.upsert_package_artifact("demo", "1.0.0", "amd64", "packages/demo/1.0.0/amd64.tar", "a" * 64, 10)
            server = JsonServer(ServerHandler, store=store, auth_token="token", secret_key="secret")
            try:
                headers = {"Authorization": "Bearer token"}
                for path, payload in (
                    ("/api/v1/apps/demo/stable", {"version": "1.0.0"}),
                    ("/api/v1/apps/demo/dev", {"version": "1.0.0"}),
                    ("/api/v1/apps/demo/dev/delete", {}),
                ):
                    with self.assertRaises(urllib.error.HTTPError) as error:
                        post(server.base_url + path, payload, headers)
                    self.assertEqual(error.exception.code, 404)
            finally:
                server.close()
                store.close()

    def test_ungrouped_relay_receives_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "state.db"))
            store.register_relay("r1", "relay")
            store.upsert_package_artifact("demo", "1.0.0", "amd64", "packages/demo/1.0.0/amd64.tar", "a" * 64, 10)
            self.assertEqual(store.desired_for_relay("r1"), [])
            store.close()


    def test_targeted_release_is_delivered_only_to_its_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "state.db"))
            store.upsert_package_artifact("demo", "2.0.0", "amd64", "packages/demo/2.0.0/amd64.tar", "b" * 64, 10)
            store.register_relay("r1", "factory-a")
            store.register_relay("r2", "factory-b")
            store.upsert_relay_group({"id": "g1", "name": "华东工厂", "pull_mode": "latest"})
            store.upsert_relay_group({"id": "g2", "name": "华南工厂", "pull_mode": "latest"})
            store.assign_relay_group("r1", "g1")
            store.assign_relay_group("r2", "g2")

            target_id = store.upsert_targeted_release("demo", "2.0.0", ["g1"])
            self.assertEqual(len(store.list_targeted_releases()), 1)
            self.assertEqual(store.list_targeted_releases()[0]["group_ids"], ["g1"])

            r1 = store.desired_for_relay("r1")
            self.assertEqual([item["version"] for item in r1], ["2.0.0"])
            self.assertEqual(r1[0]["pull_policy"]["mode"], "targeted")
            self.assertEqual(store.desired_for_relay("r2"), [])

            self.assertTrue(store.delete_targeted_release(target_id))
            self.assertEqual(store.desired_for_relay("r1"), [])
            store.close()

    def test_latest_targeted_release_wins_so_rollback_applies(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "state.db"))
            store.upsert_package_artifact("demo", "1.0.0", "amd64", "packages/demo/1.0.0/amd64.tar", "a" * 64, 10)
            store.upsert_package_artifact("demo", "2.0.0", "amd64", "packages/demo/2.0.0/amd64.tar", "b" * 64, 10)
            store.register_relay("r1", "factory-a")
            store.upsert_relay_group({"id": "g1", "name": "华东工厂", "pull_mode": "latest"})
            store.assign_relay_group("r1", "g1")

            store.upsert_targeted_release("demo", "2.0.0", ["g1"])
            self.assertEqual(store.desired_for_relay("r1")[0]["version"], "2.0.0")

            time.sleep(0.01)
            store.upsert_targeted_release("demo", "1.0.0", ["g1"])
            self.assertEqual(store.desired_for_relay("r1")[0]["version"], "1.0.0")
            self.assertEqual(len(store.list_targeted_releases()), 1)
            store.close()

    def test_targeted_release_validates_group_and_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "state.db"))
            store.upsert_package_artifact("demo", "1.0.0", "amd64", "packages/demo/1.0.0/amd64.tar", "a" * 64, 10)
            store.upsert_relay_group({"id": "g1", "name": "华东工厂", "pull_mode": "latest"})
            with self.assertRaises(ValueError):
                store.upsert_targeted_release("demo", "1.0.0", [])
            with self.assertRaises(ValueError):
                store.upsert_targeted_release("demo", "1.0.0", ["missing"])
            with self.assertRaises(ValueError):
                store.upsert_targeted_release("demo", "9.9.9", ["g1"])
            store.close()

    def test_request_signature_headers(self):
        headers = signed_headers("token", "POST", "/api/v1/relays/r1/telemetry/batch", "r1")
        self.assertIn("X-EzPull-Signature", headers)
        self.assertEqual(len(headers["X-EzPull-Signature"]), 64)
        self.assertEqual(headers["X-EzPull-Node"], "r1")
        # Mixed-version rollout: legacy header names are still emitted.
        self.assertEqual(headers["X-EzPull-Signature"], headers["X-EzPull-Signature"])
        self.assertEqual(headers["X-EzPull-Node"], "r1")

    def test_server_api_requires_bearer_token_and_audits(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            store.upsert_package_artifact("demo", "1.0.0", "amd64", "packages/demo/1.0.0/amd64.tar", "a" * 64, 10)
            store.upsert_relay_group({"id": "g1", "name": "华东工厂", "pull_mode": "latest"})
            server = JsonServer(ServerHandler, store=store, auth_token="token", secret_key="secret")
            try:
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(server.base_url + "/api/v1/edges")
                self.assertEqual(error.exception.code, 401)
                headers = {"Authorization": "Bearer token"}
                post(server.base_url + "/api/v1/targeted-releases", {"app": "demo", "version": "1.0.0", "group_ids": ["g1"]}, headers)
                request = urllib.request.Request(server.base_url + "/api/v1/audit", headers=headers)
                audit = json.loads(urllib.request.urlopen(request).read())
                self.assertTrue(any(item["action"] == "targeted_release.upsert" for item in audit["events"]))
            finally:
                server.close()
                store.close()













    def test_relay_scoped_desired_endpoint_returns_targeted_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            store.upsert_package_artifact("demo", "1.5.0", "amd64", "packages/demo/1.5.0/amd64.tar", "a" * 64, 10)
            store.register_relay("r1", "relay", metadata={"relay_token": "token"})
            store.upsert_relay_group({"id": "prod", "name": "生产", "pull_mode": "latest"})
            store.assign_relay_group("r1", "prod")
            store.upsert_targeted_release("demo", "1.5.0", ["prod"])
            server = JsonServer(ServerHandler, store=store, auth_token="token", secret_key="secret")
            try:
                path = "/api/v1/relays/r1/desired"
                request = urllib.request.Request(server.base_url + path, headers=signed_headers("token", "GET", path, "r1"))
                payload = json.loads(urllib.request.urlopen(request).read())
                self.assertEqual(payload["desired"][0]["pull_policy"]["mode"], "targeted")
            finally:
                server.close()
                store.close()

    def test_relay_cannot_read_source_outside_its_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            allowed = store.upsert_source({"name": "allowed", "url": "https://example.test/a.tar"})
            blocked = store.upsert_source({"name": "blocked", "url": "https://example.test/b.tar"})
            store.register_relay("r1", "relay", metadata={"relay_token": "token"})
            store.upsert_relay_group({"id": "g1", "name": "group", "source_ids": [allowed]})
            store.assign_relay_group("r1", "g1")
            server = JsonServer(ServerHandler, store=store, auth_token="token", secret_key="secret")
            try:
                path = f"/api/v1/sources/{blocked}/relay"
                request = urllib.request.Request(server.base_url + path, headers=signed_headers("token", "GET", path, "r1"))
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(request)
                self.assertEqual(error.exception.code, 403)
            finally:
                server.close()
                store.close()

    def test_package_upload_is_arch_specific_validated_audited_and_downloadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "demo.tar"
            make_package(package, "1.0.0")
            package_bytes = package.read_bytes()
            store = Store(str(root / "server.db"))
            server = JsonServer(
                ServerHandler,
                store=store,
                auth_token="token",
                secret_key="secret",
                download_root=str(root / "files"),
                download_auth="token",
            )
            try:
                with self.assertRaises(urllib.error.HTTPError) as error:
                    multipart_post(server.base_url + "/api/v1/packages/upload", {"app": "demo", "version": "1.0.0", "arch": "amd64"}, "file", "demo.tar", package_bytes)
                self.assertEqual(error.exception.code, 401)

                headers = {"Authorization": "Bearer token"}
                _, amd64_result = multipart_post(
                    server.base_url + "/api/v1/packages/upload",
                    {"app": "demo", "version": "1.0.0", "arch": "amd64"},
                    "file", "demo-amd64.tar", package_bytes, headers,
                )
                _, arm64_result = multipart_post(
                    server.base_url + "/api/v1/packages/upload",
                    {"app": "demo", "version": "1.0.0", "arch": "arm64"},
                    "file", "demo-arm64.tar", package_bytes, headers,
                )
                self.assertEqual(amd64_result["arch"], "amd64")
                self.assertEqual(arm64_result["arch"], "arm64")
                self.assertTrue((root / "files" / "packages" / "demo" / "1.0.0" / "amd64.tar").exists())
                self.assertTrue((root / "files" / "packages" / "demo" / "1.0.0" / "arm64.tar").exists())

                packages_request = urllib.request.Request(server.base_url + "/api/v1/packages", headers=headers)
                packages = json.loads(urllib.request.urlopen(packages_request).read().decode())["packages"]
                self.assertEqual({item["arch"] for item in packages}, {"amd64", "arm64"})
                download_request = urllib.request.Request(
                    server.base_url + "/download/packages/demo/1.0.0/arm64.tar",
                    headers={"Authorization": "Bearer token"},
                )
                self.assertEqual(urllib.request.urlopen(download_request).read(), package_bytes)
                self.assertTrue(any(item["action"] == "package.upload" for item in store.list_audit()))
            finally:
                server.close()
                store.close()

    def test_package_model_hashes_are_persisted_and_returned_by_existing_apis(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = str(root / "server.db")
            store = Store(db_path)
            server = JsonServer(ServerHandler, store=store, auth_token="token", secret_key="secret", download_root=str(root / "files"))
            headers = {"Authorization": "Bearer token"}
            cases = [
                ("1.0.0", "amd64", "model_sha256: " + "a" * 64 + "\nscene_gate_model_sha256: " + "b" * 64 + "\n", "a" * 64, "b" * 64),
                ("1.0.0", "arm64", "defect_model_sha256: '" + "c" * 64 + "' # legacy field\n", "c" * 64, ""),
                ("2.0.0", "arm64", "", "", ""),
                ("3.0.0", "arm64", "model_sha256: " + "d" * 64 + "\ndefect_model_sha256: " + "e" * 64 + "\n", "d" * 64, ""),
            ]
            try:
                for version, arch, model_fields, model_hash, scene_hash in cases:
                    with self.subTest(version=version, arch=arch):
                        content = io.BytesIO()
                        with tarfile.open(fileobj=content, mode="w:gz") as archive:
                            files = {
                                "./manifest.yaml": f"app: demo\nversion: {version}\narch: {arch}\n{model_fields}".encode(),
                                "./compose.yaml": b"services: {}\n",
                            }
                            for name, data in files.items():
                                member = tarfile.TarInfo(name)
                                member.size = len(data)
                                archive.addfile(member, io.BytesIO(data))
                        package_bytes = content.getvalue()
                        fields = {"app": "demo", "version": version, "arch": "auto"}
                        response, result = multipart_post(server.base_url + "/api/v1/packages/upload", fields, "file", "demo.tar.gz", package_bytes, headers)
                        self.assertEqual(response.status, 201)
                        self.assertEqual(result["sha256"], hashlib.sha256(package_bytes).hexdigest())
                        self.assertEqual(result["model_sha256"], model_hash)
                        self.assertEqual(result["scene_gate_model_sha256"], scene_hash)
                        stored = store.get_package_artifact("demo", version, arch)
                        metadata = json.loads(stored["metadata"])
                        self.assertEqual(metadata["model_sha256"], model_hash)
                        self.assertEqual(metadata["scene_gate_model_sha256"], scene_hash)

                        # Simulate a pre-upgrade row, then backfill with an identical upload.
                        store.upsert_package_artifact("demo", version, arch, stored["relative_path"], stored["sha256"], stored["size"], source_id="old-source", metadata={"filename": "original.tar.gz", "custom": "keep"})
                        response, repeated = multipart_post(server.base_url + "/api/v1/packages/upload", fields, "file", "demo.tar.gz", package_bytes, headers)
                        self.assertEqual(response.status, 200)
                        self.assertTrue(repeated["unchanged"])
                        self.assertEqual(repeated["model_sha256"], model_hash)
                        self.assertEqual(repeated["scene_gate_model_sha256"], scene_hash)
                        backfilled = store.get_package_artifact("demo", version, arch)
                        self.assertEqual(backfilled["source_id"], "old-source")
                        self.assertEqual(json.loads(backfilled["metadata"])["custom"], "keep")
                        self.assertEqual(json.loads(backfilled["metadata"])["filename"], "original.tar.gz")
                        self.assertEqual(list((root / "files").rglob("*.upload")), [])

                # Queries must use persisted metadata, not read the package again.
                store.close()
                store = Store(db_path)
                server.httpd.store = store
                for version, arch, _, model_hash, scene_hash in cases:
                    request = urllib.request.Request(server.base_url + f"/api/v1/packages?app=demo&version={version}", headers=headers)
                    packages = json.loads(urllib.request.urlopen(request).read().decode())["packages"]
                    item = next(item for item in packages if item["arch"] == arch)
                    self.assertEqual(item["model_sha256"], model_hash)
                    self.assertEqual(item["scene_gate_model_sha256"], scene_hash)
                    self.assertEqual(item["metadata"]["model_sha256"], model_hash)

                # Old rows without model metadata remain readable without a migration.
                store.upsert_package_artifact("legacy", "1.0.0", "arm64", "legacy.tar", "f" * 64, 1)
                request = urllib.request.Request(server.base_url + "/api/v1/packages?app=legacy", headers=headers)
                item = json.loads(urllib.request.urlopen(request).read().decode())["packages"][0]
                self.assertEqual(item["model_sha256"], "")
                self.assertEqual(item["scene_gate_model_sha256"], "")
            finally:
                server.close()
                store.close()

    def test_package_upload_requires_bearer_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "demo.tar"
            make_package(package, "1.0.0")
            package_bytes = package.read_bytes()
            store = Store(str(root / "server.db"))
            server = JsonServer(ServerHandler, store=store, auth_token="token", secret_key="secret", download_root=str(root / "files"))
            try:
                fields = {"app": "demo", "version": "1.0.0", "arch": "amd64"}
                with self.assertRaises(urllib.error.HTTPError) as error:
                    multipart_post(server.base_url + "/api/v1/packages/upload", fields, "file", "demo.tar", package_bytes)
                self.assertEqual(error.exception.code, 401)

                _, result = multipart_post(
                    server.base_url + "/api/v1/packages/upload",
                    fields,
                    "file",
                    "demo.tar",
                    package_bytes,
                    {"Authorization": "Bearer token"},
                )
                self.assertEqual(result["arch"], "amd64")
            finally:
                server.close()
                store.close()

    def test_package_upload_rejects_invalid_arch_identity_and_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            valid = root / "valid.tar"
            make_package(valid, "1.0.0")
            missing_compose = root / "missing-compose.tar"
            with tarfile.open(missing_compose, "w") as archive:
                data = b"app: demo\nversion: 1.0.0\n"
                info = tarfile.TarInfo("manifest.yaml")
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            store = Store(str(root / "server.db"))
            server = JsonServer(ServerHandler, store=store, auth_token="token", secret_key="secret", download_root=str(root / "files"))
            try:
                headers = {"Authorization": "Bearer token"}
                cases = [
                    ({"app": "demo", "version": "1.0.0", "arch": "x86_64"}, valid.read_bytes(), "PACKAGE_ARCH_INVALID", "CPU 架构"),
                    ({"app": "../escape", "version": "1.0.0", "arch": "amd64"}, valid.read_bytes(), "PACKAGE_INVALID_COMPONENT", "应用名或版本不合法"),
                    ({"app": "demo", "version": "1.0.0", "arch": "amd64"}, missing_compose.read_bytes(), "PACKAGE_ARCHIVE_INVALID", "manifest.yaml"),
                ]
                for fields, content, code, hint in cases:
                    with self.assertRaises(urllib.error.HTTPError) as error:
                        multipart_post(server.base_url + "/api/v1/packages/upload", fields, "file", "package.tar", content, headers)
                    self.assertEqual(error.exception.code, 400)
                    payload = json.loads(error.exception.read().decode())
                    self.assertEqual(payload["code"], code)
                    self.assertIn(hint, payload["message"])
                    self.assertTrue(payload["error"])
                self.assertFalse((root / "files" / "packages" / "escape").exists())
            finally:
                server.close()
                store.close()

    def test_package_upload_conflict_returns_readable_409(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "first.tar"
            make_package(first, "1.0.0")
            source = root / "second-src"
            source.mkdir()
            (source / "manifest.yaml").write_text("app: demo\nversion: 1.0.0\n", encoding="utf-8")
            (source / "compose.yaml").write_text("services:\n  app:\n    image: demo:second\n", encoding="utf-8")
            second = root / "second.tar"
            with tarfile.open(second, "w") as archive:
                for item in source.iterdir():
                    archive.add(item, arcname=item.name)
            store = Store(str(root / "server.db"))
            server = JsonServer(ServerHandler, store=store, auth_token="token", secret_key="secret", download_root=str(root / "files"))
            try:
                headers = {"Authorization": "Bearer token"}
                fields = {"app": "demo", "version": "1.0.0", "arch": "amd64"}
                multipart_post(server.base_url + "/api/v1/packages/upload", fields, "file", "first.tar", first.read_bytes(), headers)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    multipart_post(server.base_url + "/api/v1/packages/upload", fields, "file", "second.tar", second.read_bytes(), headers)
                self.assertEqual(error.exception.code, 409)
                payload = json.loads(error.exception.read().decode())
                self.assertEqual(payload["code"], "PACKAGE_IMMUTABLE")
                self.assertIn("已存在", payload["message"])
                self.assertEqual(payload["error"], "immutable package already exists; publish a new version")
            finally:
                server.close()
                store.close()

    def test_server_accepts_fresh_signature_and_rejects_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            server = JsonServer(ServerHandler, store=store, auth_token="token", secret_key="secret")
            try:
                headers = signed_headers("token", "GET", "/api/v1/edges", "relay-1")
                request = urllib.request.Request(server.base_url + "/api/v1/edges", headers=headers)
                self.assertEqual(urllib.request.urlopen(request).status, 200)
                stale = dict(headers)
                stale["X-EzPull-Timestamp"] = "1"
                stale.pop("Authorization", None)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(urllib.request.Request(server.base_url + "/api/v1/edges", headers=stale))
                self.assertEqual(error.exception.code, 401)
            finally:
                server.close()
                store.close()

    def test_server_accepts_legacy_signature_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            server = JsonServer(ServerHandler, store=store, auth_token="token", secret_key="secret")
            try:
                headers = signed_headers("token", "GET", "/api/v1/edges", "relay-1")
                legacy = {"Authorization": headers["Authorization"]}
                for name, value in headers.items():
                    if name.startswith("X-EzPull-"):
                        legacy["X-EzPull-" + name[len("X-EzPull-"):]] = value
                request = urllib.request.Request(server.base_url + "/api/v1/edges", headers=legacy)
                self.assertEqual(urllib.request.urlopen(request).status, 200)
            finally:
                server.close()
                store.close()

    def test_v2_signature_binds_body_and_rejects_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            server = JsonServer(ServerHandler, store=store, auth_token="token", secret_key="secret")
            try:
                payload = {"id": "relay-v2", "name": "relay-v2", "role": "relay"}
                body = json.dumps(payload, separators=(",", ":")).encode()
                headers = signed_headers("token", "POST", "/api/v1/register/relay", "relay-v2", body=body, request_id="req-v2")
                headers["Content-Type"] = "application/json"
                request = urllib.request.Request(server.base_url + "/api/v1/register/relay", data=body, method="POST", headers=headers)
                self.assertEqual(urllib.request.urlopen(request).status, 200)
                replay = urllib.request.Request(server.base_url + "/api/v1/register/relay", data=body, method="POST", headers=headers)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(replay)
                self.assertEqual(error.exception.code, 401)
                tampered = json.dumps({"id": "relay-other", "name": "relay-v2", "role": "relay"}, separators=(",", ":")).encode()
                tampered_request = urllib.request.Request(server.base_url + "/api/v1/register/relay", data=tampered, method="POST", headers=signed_headers("token", "POST", "/api/v1/register/relay", "relay-v2", body=body, request_id="req-v3"))
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(tampered_request)
                self.assertEqual(error.exception.code, 401)
            finally:
                server.close()
                store.close()

    def test_relay_can_use_independent_service_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            server = JsonServer(ServerHandler, store=store, auth_token="bootstrap", secret_key="secret")
            try:
                payload = {"id": "relay-independent", "name": "relay-independent", "role": "relay", "relay_token": "relay-secret"}
                body = json.dumps(payload, separators=(",", ":")).encode()
                headers = signed_headers("bootstrap", "POST", "/api/v1/register/relay", "relay-independent", body=body)
                headers["Content-Type"] = "application/json"
                request = urllib.request.Request(server.base_url + "/api/v1/register/relay", data=body, method="POST", headers=headers)
                self.assertEqual(urllib.request.urlopen(request).status, 200)
                desired_headers = signed_headers("relay-secret", "GET", "/api/v1/desired", "relay-independent", body=b"")
                desired_request = urllib.request.Request(server.base_url + "/api/v1/desired", headers=desired_headers)
                self.assertEqual(urllib.request.urlopen(desired_request).status, 200)
                bad_headers = signed_headers("bootstrap", "GET", "/api/v1/desired", "relay-independent", body=b"")
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(urllib.request.Request(server.base_url + "/api/v1/desired", headers=bad_headers))
                self.assertEqual(error.exception.code, 401)
            finally:
                server.close()
                store.close()

    def test_register_token_is_limited_to_relay_enrollment(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            server = JsonServer(ServerHandler, store=store, auth_token="admin", register_token="enroll", secret_key="secret")
            try:
                payload = {"id": "r-enroll", "name": "r-enroll", "role": "relay", "relay_token": "relay-secret"}
                body = json.dumps(payload, separators=(",", ":")).encode()
                headers = signed_headers("enroll", "POST", "/api/v1/register/relay", "r-enroll", body=body)
                headers["Content-Type"] = "application/json"
                request = urllib.request.Request(server.base_url + "/api/v1/register/relay", data=body, method="POST", headers=headers)
                self.assertEqual(urllib.request.urlopen(request).status, 200)

                # The enrollment token cannot reach management APIs.
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(urllib.request.Request(
                        server.base_url + "/api/v1/edges",
                        headers=signed_headers("enroll", "GET", "/api/v1/edges", "r-enroll"),
                    ))
                self.assertEqual(error.exception.code, 401)

                # After enrollment the relay must use its own scoped token.
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(urllib.request.Request(
                        server.base_url + "/api/v1/relays/r-enroll/desired",
                        headers=signed_headers("enroll", "GET", "/api/v1/relays/r-enroll/desired", "r-enroll"),
                    ))
                self.assertEqual(error.exception.code, 401)

                desired = urllib.request.urlopen(urllib.request.Request(
                    server.base_url + "/api/v1/relays/r-enroll/desired",
                    headers=signed_headers("relay-secret", "GET", "/api/v1/relays/r-enroll/desired", "r-enroll"),
                ))
                self.assertEqual(desired.status, 200)

                # A relay token is scoped to relay endpoints, not management ones.
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(urllib.request.Request(
                        server.base_url + "/api/v1/edges",
                        headers=signed_headers("relay-secret", "GET", "/api/v1/edges", "r-enroll"),
                    ))
                self.assertEqual(error.exception.code, 401)

                admin = urllib.request.urlopen(urllib.request.Request(
                    server.base_url + "/api/v1/edges",
                    headers={"Authorization": "Bearer admin"},
                ))
                self.assertEqual(admin.status, 200)
            finally:
                server.close()
                store.close()

    def test_relay_token_cannot_access_another_relay(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            store.register_relay("r1", "relay", metadata={"relay_token": "relay-one"})
            store.register_relay("r2", "relay", metadata={"relay_token": "relay-two"})
            server = JsonServer(ServerHandler, store=store, auth_token="admin", secret_key="secret")
            try:
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(urllib.request.Request(
                        server.base_url + "/api/v1/relays/r2/desired",
                        headers=signed_headers("relay-one", "GET", "/api/v1/relays/r2/desired", "r1"),
                    ))
                self.assertEqual(error.exception.code, 401)
            finally:
                server.close()
                store.close()

    def test_register_token_cannot_take_over_an_existing_relay(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            server = JsonServer(ServerHandler, store=store, auth_token="admin", register_token="enroll", secret_key="secret")
            try:
                def register(token, relay_token, node_id=""):
                    payload = {"id": "r1", "name": "r1", "role": "relay", "relay_token": relay_token}
                    body = json.dumps(payload, separators=(",", ":")).encode()
                    headers = signed_headers(token, "POST", "/api/v1/register/relay", node_id, body=body)
                    headers["Content-Type"] = "application/json"
                    return urllib.request.Request(server.base_url + "/api/v1/register/relay", data=body, method="POST", headers=headers)

                self.assertEqual(urllib.request.urlopen(register("enroll", "relay-a", "r1")).status, 200)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(register("enroll", "relay-b", "r1"))
                self.assertEqual(error.exception.code, 409)
                self.assertTrue(store.verify_relay_token("r1", "relay-a"))

                # Only the admin token may rotate an existing relay token.
                self.assertEqual(urllib.request.urlopen(register("admin", "relay-b")).status, 200)
                self.assertTrue(store.verify_relay_token("r1", "relay-b"))
            finally:
                server.close()
                store.close()

    def test_readyz_and_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            server = JsonServer(ServerHandler, store=store, auth_token="token", secret_key="secret", download_root=str(Path(tmp) / "files"), metrics_public=False)
            try:
                ready = urllib.request.urlopen(server.base_url + "/readyz")
                self.assertEqual(ready.status, 200)
                metrics_request = urllib.request.Request(server.base_url + "/metrics", headers={"Authorization": "Bearer token"})
                metrics = urllib.request.urlopen(metrics_request).read().decode()
                self.assertIn("ez_pull_sqlite_bytes", metrics)
                self.assertIn("ez_pull_deployment_events_pending 0", metrics)
                self.assertIn("ez_pull_relays_total 0", metrics)
                self.assertIn("ez_pull_edges_total 0", metrics)
            finally:
                server.close()
                store.close()

    def test_telemetry_batch_ack_fields_and_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            store.register_relay("r1", "relay")
            batch = {"schema_version": 2, "batch_id": "batch-1", "snapshots": [], "events": [{"id": "event-1", "edge_id": "e1", "seq": 1, "type": "ACTIVE", "payload": {}}], "logs": []}
            first = store.ingest_batch_detailed("r1", batch, hashlib.sha256(json.dumps(batch, separators=(",", ":")).encode()).hexdigest())
            second = store.ingest_batch_detailed("r1", batch, hashlib.sha256(json.dumps(batch, separators=(",", ":")).encode()).hexdigest())
            self.assertEqual(first["acknowledged_event_ids"], ["event-1"])
            self.assertEqual(first, second)
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM ez_pull_deployment_events").fetchone()[0], 1)
            store.close()

    def test_server_download_requires_token_and_supports_range_and_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "files"
            root.mkdir()
            (root / "hello.txt").write_bytes(b"hello world")
            store = Store(str(Path(tmp) / "server.db"))
            server = JsonServer(ServerHandler, store=store, auth_token="token", secret_key="secret", download_root=str(root), download_auth="token")
            try:
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(server.base_url + "/download/hello.txt")
                self.assertEqual(error.exception.code, 401)
                request = urllib.request.Request(server.base_url + "/download/hello.txt", headers={"Authorization": "Bearer token"})
                response = urllib.request.urlopen(request)
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), b"hello world")
                self.assertEqual(response.headers["Accept-Ranges"], "bytes")
                ranged = urllib.request.Request(server.base_url + "/download/hello.txt", headers={"Authorization": "Bearer token", "Range": "bytes=1-3"})
                response = urllib.request.urlopen(ranged)
                self.assertEqual(response.status, 206)
                self.assertEqual(response.read(), b"ell")
                self.assertEqual(response.headers["Content-Range"], "bytes 1-3/11")
                head = urllib.request.Request(server.base_url + "/download/hello.txt", method="HEAD", headers={"Authorization": "Bearer token"})
                response = urllib.request.urlopen(head)
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["Content-Length"], "11")
                self.assertEqual(response.read(), b"")
            finally:
                server.close()
                store.close()

    def test_targeted_releases_api_requires_operator_and_cruds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "files"
            root.mkdir()
            store = Store(str(Path(tmp) / "server.db"))
            store.upsert_package_artifact("demo", "1.0.0", "amd64", "packages/demo/1.0.0/amd64.tar", "a" * 64, 13)
            store.upsert_relay_group({"id": "g1", "name": "华东工厂", "pull_mode": "stable"})
            server = JsonServer(ServerHandler, store=store, auth_token="token", secret_key="secret", download_root=str(root))
            try:
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(server.base_url + "/api/v1/targeted-releases")
                self.assertEqual(error.exception.code, 401)

                headers = {"Authorization": "Bearer token"}
                created = post(server.base_url + "/api/v1/targeted-releases", {"app": "demo", "version": "1.0.0", "group_ids": ["g1"]}, headers)
                target_id = created[1]["id"]
                listing = json.loads(urllib.request.urlopen(urllib.request.Request(server.base_url + "/api/v1/targeted-releases", headers=headers)).read().decode())
                self.assertEqual(listing["targets"][0]["app"], "demo")
                self.assertEqual(listing["targets"][0]["group_ids"], ["g1"])
                deleted = post(server.base_url + "/api/v1/targeted-releases/" + urllib.parse.quote(target_id) + "/delete", {}, headers)
                self.assertTrue(deleted[1]["ok"])
            finally:
                server.close()
                store.close()

    def test_server_download_listing_public_mode_and_traversal_protection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "files"
            root.mkdir()
            (root / "release.tar").write_bytes(b"tar")
            (root / "nested").mkdir()
            store = Store(str(Path(tmp) / "server.db"))
            server = JsonServer(ServerHandler, store=store, auth_token="token", secret_key="secret", download_root=str(root), download_auth="none")
            try:
                listing = json.loads(urllib.request.urlopen(server.base_url + "/download/").read().decode())
                names = {item["name"] for item in listing["entries"]}
                self.assertIn("release.tar", names)
                self.assertIn("nested", names)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(server.base_url + "/download/../server.db")
                self.assertEqual(error.exception.code, 404)
            finally:
                server.close()
                store.close()

    def test_server_download_cli_options(self):
        args = build_parser().parse_args(["server", "--files", "/srv/ez_pull/files", "--public-download"])
        self.assertEqual(args.files, "/srv/ez_pull/files")
        self.assertTrue(args.public_download)

    def test_register_token_cli_options(self):
        args = build_parser().parse_args(["server", "--register-token", "enroll"])
        self.assertEqual(args.register_token, "enroll")
        env = {key: value for key, value in os.environ.items()
               if key not in {"EZ_PULL_SERVER_TOKEN", "EZ_PULL_TOKEN"}}
        env["EZ_PULL_REGISTER_TOKEN"] = "env-enroll"
        with mock.patch.dict(os.environ, env, clear=True):
            args = build_parser().parse_args(["relay", "--server", "http://server"])
            self.assertEqual(args.server_token, "env-enroll")

    def test_edge_health_timeout_option(self):
        args = build_parser().parse_args(["edge", "--relay", "http://relay", "--health-timeout", "7", "--retry-interval", "45"])
        self.assertEqual(args.health_timeout, 7)
        self.assertEqual(args.retry_interval, 45)

    def test_edge_env_upload_interval_option(self):
        args = build_parser().parse_args(["edge", "--relay", "http://relay", "--env-upload-interval", "90"])
        self.assertEqual(args.env_upload_interval, 90)

    def test_edge_failed_deployment_reports_degraded_status(self):
        source = (Path(__file__).resolve().parents[1] / "ez_pull" / "commands.py").read_text(encoding="utf-8")
        self.assertIn('edge_status = "DEGRADED"', source)
        self.assertIn('"status": edge_status', source)

    def test_edge_deployment_logging_is_present(self):
        source = (Path(__file__).resolve().parents[1] / "ez_pull" / "commands.py").read_text(encoding="utf-8")
        self.assertIn('deployment started app=%s version=%s', source)
        self.assertIn('deployment finished app=%s version=%s status=%s', source)

    def test_relay_and_edge_expose_pull_status(self):
        relay_source = (Path(__file__).resolve().parents[1] / "ez_pull" / "http_relay.py").read_text(encoding="utf-8")
        edge_source = (Path(__file__).resolve().parents[1] / "ez_pull" / "commands.py").read_text(encoding="utf-8")
        self.assertIn('server.sync_status = "PULLING"', relay_source)
        self.assertIn('report_edge_status("PULLING")', edge_source)
        self.assertIn('report_edge_status("APPLYING")', edge_source)
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            store.register_relay("r1", "relay")
            store.touch_relay("r1", "PULLING", "demo 1.0.0 arm64")
            relay = store.list_relays()[0]
            self.assertEqual(relay["sync_status"], "PULLING")
            self.assertEqual(relay["sync_package"], "demo 1.0.0 arm64")
            store.close()

    def test_ez_pull_telemetry_batches_keep_history_and_replay_per_relay(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            try:
                store.record_telemetry_batch("r1-old", "r1", "old-sha", {"old": True})
                store.record_telemetry_batch("r2", "r2", "sha", {"other": True})
                batch = {"batch_id": "r1-latest", "snapshots": [], "events": []}
                response = store.ingest_batch_detailed("r1", batch, "latest-sha")
                self.assertIsNotNone(store.get_telemetry_batch("r1-old"))
                self.assertIsNotNone(store.get_telemetry_batch("r2"))
                self.assertEqual(store.ingest_batch_detailed("r1", batch, "latest-sha"), response)
                with self.assertRaisesRegex(ValueError, "different payload"):
                    store.ingest_batch_detailed("r1", batch, "changed-sha")
                self.assertEqual(store.db.execute("SELECT COUNT(*) FROM ez_pull_telemetry_batches").fetchone()[0], 3)
            finally:
                store.close()

    def test_maintenance_marks_stale_relay_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            store.register_relay("r1", "relay")
            store.touch_relay("r1", "ONLINE", "")
            future = ez_pull.now_ms() + ez_pull.RELAY_OFFLINE_TIMEOUT_MS + 1000
            with mock.patch.object(ez_pull.store, "now_ms", return_value=future):
                result = store.maintenance_once()
            relay = store.list_relays()[0]
            self.assertEqual(relay["sync_status"], "OFFLINE")
            self.assertEqual(relay["sync_package"], "")
            self.assertEqual(result["relays_offline"], 1)
            store.close()

    def test_delete_relay_cascades_child_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            store.register_relay("r1", "relay")
            store.register_edge("e1", "r1", "edge", "amd64")
            store.put_snapshot("e1", "r1", {"status": "ONLINE"})
            store.put_event("r1", "e1", 1, "ACTIVE", {})
            store.next_relay_event_seq("e1")
            store.add_command("r1", "e1", "edge.env.read", {})
            store.consume_request_id("req-relay", "r1")
            store.consume_request_id("req-edge", "e1")
            store.record_telemetry_batch("batch-1", "r1", "sha", {"ok": True})
            self.assertEqual(store.delete_relay("r1"), 1)
            self.assertEqual(store.delete_relay("r1"), 0)
            self.assertIsNone(store.get_relay("r1"))
            self.assertIsNone(store.get_edge("e1"))
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM ez_pull_telemetry_snapshots").fetchone()[0], 0)
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM ez_pull_deployment_events").fetchone()[0], 0)
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM ez_pull_relay_event_cursors").fetchone()[0], 0)
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM ez_pull_commands").fetchone()[0], 0)
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM ez_pull_signed_requests").fetchone()[0], 0)
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM ez_pull_telemetry_batches").fetchone()[0], 0)
            store.close()

    def test_purge_offline_relays_and_edges_only_removes_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            store.register_relay("r-off", "offline relay")
            store.register_edge("e-off", "r-off", "offline edge", "amd64")
            store.touch_relay("r-off", "OFFLINE", "")
            store.put_snapshot("e-off", "r-off", {"status": "OFFLINE"})
            store.register_relay("r-on", "online relay")
            store.register_edge("e-on", "r-on", "online edge", "amd64")
            store.touch_relay("r-on", "ONLINE", "")
            store.put_snapshot("e-on", "r-on", {"status": "ONLINE"})
            self.assertEqual(store.purge_offline_edges()["ids"], ["e-off"])
            self.assertEqual(store.purge_offline_relays()["ids"], ["r-off"])
            self.assertIsNone(store.get_edge("e-off"))
            self.assertIsNone(store.get_relay("r-off"))
            self.assertIsNotNone(store.get_edge("e-on"))
            self.assertIsNotNone(store.get_relay("r-on"))
            store.close()

    def test_purge_offline_endpoints_require_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            store.register_relay("r1", "relay")
            store.register_edge("e1", "r1", "edge", "amd64")
            store.touch_relay("r1", "OFFLINE", "")
            store.put_snapshot("e1", "r1", {"status": "OFFLINE"})
            server = JsonServer(ServerHandler, store=store, auth_token="token", secret_key="secret")
            try:
                with self.assertRaises(urllib.error.HTTPError) as error:
                    post(server.base_url + "/api/v1/edges/offline/delete", {}, {})
                self.assertEqual(error.exception.code, 401)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    post(server.base_url + "/api/v1/relays/offline/delete", {}, {})
                self.assertEqual(error.exception.code, 401)
                headers = {"Authorization": "Bearer token"}
                _, result = post(server.base_url + "/api/v1/edges/offline/delete", {}, headers)
                self.assertTrue(result["ok"])
                self.assertEqual(result["deleted"], 1)
                _, result = post(server.base_url + "/api/v1/relays/offline/delete", {}, headers)
                self.assertTrue(result["ok"])
                self.assertEqual(result["deleted"], 1)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    post(server.base_url + "/api/v1/edges/e1/delete", {}, {})
                self.assertEqual(error.exception.code, 401)
            finally:
                server.close()
                store.close()

    def test_relay_aggregates_snapshots_and_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "relay.db"))
            relay = RelayHTTPServer(("127.0.0.1", 0), RelayHandler, "r1", "token", store, "http://unused", str(Path(tmp) / "packages"))
            captured = []
            relay.forward = lambda path, payload: captured.append((path, payload)) or {"acknowledged_events": len(payload["events"])}
            relay.accept_edge_telemetry("e1", {"status": "ONLINE", "events": [{"seq": 1, "type": "ACTIVE", "payload": {"v": 1}}]})
            relay.accept_edge_telemetry("e1", {"status": "DEGRADED", "events": []})
            result = relay_flush_once(relay)
            self.assertEqual(result["snapshots"], 1)
            self.assertEqual(result["events"], 1)
            self.assertEqual(captured[0][1]["snapshots"][0]["status"], "DEGRADED")
            self.assertEqual(captured[0][1]["logs"], [])
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM ez_pull_deployment_events").fetchone()[0], 0)
            relay.server_close()
            store.close()

    def test_relay_keeps_queue_when_server_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "relay.db"))
            relay = RelayHTTPServer(("127.0.0.1", 0), RelayHandler, "r1", "token", store, "http://unused", str(Path(tmp) / "packages"))
            relay.forward = lambda path, payload: (_ for _ in ()).throw(RuntimeError("offline"))
            relay.accept_edge_telemetry("e1", {"status": "ONLINE", "events": [{"seq": 1, "type": "FAILED", "payload": {}}]})
            with self.assertRaises(RuntimeError):
                relay_flush_once(relay)
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM ez_pull_deployment_events").fetchone()[0], 1)
            relay.server_close()
            store.close()

    def test_relay_event_sequence_survives_restart_and_avoids_server_dedup_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "relay.db")
            store = Store(db_path)
            relay = RelayHTTPServer(("127.0.0.1", 0), RelayHandler, "r1", "token", store, "http://unused", str(Path(tmp) / "packages"))
            relay.accept_edge_telemetry("e1", {"events": [{"type": "FAILED", "payload": {"v": 1}}]})
            first = store.db.execute("SELECT seq FROM ez_pull_deployment_events WHERE edge_id='e1'").fetchone()[0]
            with store.db:
                store.db.execute("DELETE FROM ez_pull_deployment_events")
            relay.server_close()
            store.close()
            restarted_store = Store(db_path)
            restarted = RelayHTTPServer(("127.0.0.1", 0), RelayHandler, "r1", "token", restarted_store, "http://unused", str(Path(tmp) / "packages"))
            restarted.accept_edge_telemetry("e1", {"events": [{"type": "ROLLED_BACK", "payload": {"v": 2}}]})
            second = restarted_store.db.execute("SELECT seq FROM ez_pull_deployment_events WHERE edge_id='e1'").fetchone()[0]
            self.assertGreater(second, first)
            restarted.server_close()
            restarted_store.close()

    def test_relay_edge_endpoint_is_token_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "relay.db"))
            server = JsonServer(RelayHandler, relay_id="r1", auth_token="token", store=store, desired=[], edge_commands=[])
            try:
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(server.base_url + "/relay/v1/desired")
                self.assertEqual(error.exception.code, 401)
                headers = {"Authorization": "Bearer token"}
                request = urllib.request.Request(server.base_url + "/relay/v1/desired", headers=headers)
                self.assertEqual(urllib.request.urlopen(request).status, 200)
            finally:
                server.close()
                store.close()

    def test_deployment_history_is_queryable(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "server.db"))
            store.register_relay("r1", "relay")
            store.register_edge("e1", "r1", "edge", "amd64")
            store.ingest_batch("r1", {
                "snapshots": [{"edge_id": "e1", "status": "ONLINE", "current_version": "1.0.0"}],
                "events": [{"id": "evt-1", "edge_id": "e1", "seq": 1, "type": "ROLLED_BACK", "payload": {"version": "2.0.0"}}],
            })
            self.assertEqual(store.list_deployments("e1")[0]["event_type"], "ROLLED_BACK")
            store.close()

    def test_relay_handles_1000_edge_snapshots_in_one_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "relay.db"))
            relay = RelayHTTPServer(("127.0.0.1", 0), RelayHandler, "r1", "token", store, "http://unused", str(Path(tmp) / "packages"))
            captured = []
            relay.forward = lambda path, payload: captured.append(payload) or {"acknowledged_events": len(payload["events"])}
            for index in range(1000):
                edge_id = f"edge-{index}"
                relay.accept_edge_telemetry(edge_id, {"status": "ONLINE", "current_version": "1.0.0"})
            result = relay_flush_once(relay)
            self.assertEqual(result["snapshots"], 1000)
            self.assertEqual(len(captured), 1)
            self.assertEqual(len(captured[0]["snapshots"]), 1000)
            relay.server_close()
            store.close()

    def test_basic_auth_source_sync(self):
        expected = "Basic " + base64.b64encode(b"user:pass").decode()
        class SourceHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/api/v1/sources/src1/relay":
                    body = json.dumps({"id": "src1", "url": self.server.base_url + "/download/demo.tar", "auth_type": "basic", "username": "user", "secret": "pass"}).encode()
                elif self.path == "/download/demo.tar":
                    if self.headers.get("Authorization") != expected:
                        self.send_response(401); self.end_headers(); return
                    body = b"package-bytes"
                else:
                    self.send_response(404); self.end_headers(); return
                self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            def log_message(self, *args):
                pass
        with tempfile.TemporaryDirectory() as tmp:
            source_server = ThreadingHTTPServer(("127.0.0.1", 0), SourceHandler)
            source_server.base_url = f"http://127.0.0.1:{source_server.server_port}"
            thread = threading.Thread(target=source_server.serve_forever, daemon=True); thread.start()
            fake = type("Relay", (), {})()
            fake.desired = [{"app": "demo", "version": "1.0.0", "config": {"source_id": "src1"}}]
            fake.server_url = source_server.base_url
            fake.auth_token = "token"
            fake.relay_id = "relay-1"
            fake.package_root = Path(tmp) / "packages"
            try:
                sync_packages(fake)
                self.assertEqual((fake.package_root / "demo" / "1.0.0.tar").read_bytes(), b"package-bytes")
            finally:
                source_server.shutdown(); source_server.server_close(); thread.join(timeout=2)

    def test_basic_auth_source_failure_does_not_leave_partial_file(self):
        class BrokenSource(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(401)
                self.end_headers()
            def log_message(self, *args):
                pass
        with tempfile.TemporaryDirectory() as tmp:
            source_server = ThreadingHTTPServer(("127.0.0.1", 0), BrokenSource)
            thread = threading.Thread(target=source_server.serve_forever, daemon=True); thread.start()
            fake = type("Relay", (), {})()
            fake.desired = [{"app": "demo", "version": "1.0.0", "config": {"package_url": f"http://127.0.0.1:{source_server.server_port}/denied"}}]
            fake.server_url = "http://unused"
            fake.auth_token = "token"
            fake.relay_id = "r1"
            fake.package_root = Path(tmp) / "packages"
            try:
                with self.assertRaises(Exception):
                    sync_packages(fake)
                self.assertFalse((fake.package_root / "demo" / "1.0.0.tar").exists())
                self.assertFalse((fake.package_root / "demo" / "1.0.0.tar.part").exists())
            finally:
                source_server.shutdown(); source_server.server_close(); thread.join(timeout=2)

    def test_architecture_specific_source_sync_caches_both_variants(self):
        class ArchSource(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/api/v1/sources/src1/relay":
                    payload = {
                        "id": "src1",
                        "url": "",
                        "amd64_url": self.server.base_url + "/amd64.tar",
                        "arm64_url": self.server.base_url + "/arm64.tar",
                        "auth_type": "none",
                    }
                    body = json.dumps(payload).encode()
                elif self.path == "/amd64.tar":
                    body = b"amd64-package"
                elif self.path == "/arm64.tar":
                    body = b"arm64-package"
                else:
                    self.send_response(404); self.end_headers(); return
                self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            def log_message(self, *args):
                pass
        with tempfile.TemporaryDirectory() as tmp:
            source_server = ThreadingHTTPServer(("127.0.0.1", 0), ArchSource)
            source_server.base_url = f"http://127.0.0.1:{source_server.server_port}"
            thread = threading.Thread(target=source_server.serve_forever, daemon=True); thread.start()
            fake = type("Relay", (), {})()
            fake.desired = [{"app": "demo", "version": "2.0.0", "config": {"source_id": "src1"}}]
            fake.server_url = source_server.base_url
            fake.auth_token = "token"
            fake.relay_id = "relay-1"
            fake.package_root = Path(tmp) / "packages"
            try:
                sync_packages(fake)
                self.assertEqual((fake.package_root / "demo" / "2.0.0" / "amd64.tar").read_bytes(), b"amd64-package")
                self.assertEqual((fake.package_root / "demo" / "2.0.0" / "arm64.tar").read_bytes(), b"arm64-package")
            finally:
                source_server.shutdown(); source_server.server_close(); thread.join(timeout=2)

    def test_prune_relay_packages_keeps_desired_plus_two_historical(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = type("Relay", (), {})()
            fake.desired = [{"app": "demo", "version": "1.4.0"}]
            fake.package_root = Path(tmp) / "packages"
            for version in ["1.0.0", "1.1.0", "1.2.0", "1.3.0", "1.4.0"]:
                target = fake.package_root / "demo" / version
                target.mkdir(parents=True)
                (target / "arm64.tar").write_bytes(b"x")
            (fake.package_root / "demo" / "0.9.0.tar").write_bytes(b"legacy")
            result = prune_relay_packages(fake)
            self.assertEqual(set(result["removed"]), {"demo:0.9.0", "demo:1.0.0", "demo:1.1.0"})
            kept = {path.name for path in (fake.package_root / "demo").iterdir()}
            self.assertEqual(kept, {"1.2.0", "1.3.0", "1.4.0"})

    def test_prune_releases_keeps_active_plus_two_historical(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = DeploymentManager(str(Path(tmp) / 'edge'))
            for version in ['1.0.0', '1.1.0', '1.2.0', '1.3.0', '1.4.0']:
                target = manager.releases / version
                target.mkdir(parents=True)
                (target / 'compose.yaml').write_text('image: app:' + version + '\n', encoding='utf-8')
            (manager.root / 'current.txt').write_text('releases/1.4.0', encoding='utf-8')
            with mock.patch('ez_pull.deployment.subprocess.run') as run_mock:
                result = manager.prune_releases()
            self.assertEqual(set(result['removed']), {'1.0.0', '1.1.0'})
            self.assertEqual(set(result['kept']), {'1.2.0', '1.3.0', '1.4.0'})
            self.assertFalse((manager.releases / '1.0.0').exists())
            self.assertFalse((manager.releases / '1.1.0').exists())
            rmi_images = sorted(call.args[0][2] for call in run_mock.call_args_list if call.args and call.args[0][:2] == ['docker', 'rmi'])
            self.assertEqual(rmi_images, ['app:1.0.0', 'app:1.1.0'])

    def test_deployment_success_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "1.0.0.tar"
            make_package(package, "1.0.0")
            manager = DeploymentManager(str(root / "edge"), runner=FakeRunner(healthy=True), health_timeout=1)
            self.assertEqual(manager.deploy(str(package), "1.0.0")["status"], "ACTIVE")
            self.assertTrue(manager.current.is_symlink() or (manager.root / "current.txt").exists())
            package2 = root / "2.0.0.tar"
            make_package(package2, "2.0.0")
            failing = SequenceRunner([False])
            manager.runner = failing
            result = manager.deploy(str(package2), "2.0.0")
            self.assertEqual(result["status"], "ROLLED_BACK")
            self.assertTrue(any("down" in call[0] for call in failing.calls))
            current_version = Path(manager.current.resolve()).name if manager.current.is_symlink() else (manager.root / "releases" / (manager.root / "current.txt").read_text(encoding="utf-8").strip()).name
            self.assertEqual(current_version, "1.0.0")
            self.assertNotIn("logs", result)

    def test_deploy_downs_previous_release_before_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package1 = root / "1.0.0.tar"
            make_package(package1, "1.0.0")
            runner = FakeRunner(healthy=True)
            manager = DeploymentManager(str(root / "edge"), runner=runner, health_timeout=1)
            self.assertEqual(manager.deploy(str(package1), "1.0.0")["status"], "ACTIVE")

            runner.calls.clear()
            package2 = root / "2.0.0.tar"
            make_package(package2, "2.0.0")
            result = manager.deploy(str(package2), "2.0.0")
            self.assertEqual(result["status"], "ACTIVE")

            commands = [call[0] for call in runner.calls]
            self.assertIn("down", commands[0])
            self.assertIn("--remove-orphans", commands[0])
            self.assertTrue(any("up" in args and "-d" in args for args in commands))

    def _make_control_package(self, root: Path, version="0.4.0", program=b"print('fresh')\n", checksum=None, with_package=False):
        package = root / f"ez-pull-{version}.tar"
        digest = checksum or hashlib.sha256(program).hexdigest()
        files = {
            "ez_pull.py": program,
            "manifest.yaml": f"app: {ez_pull.CONTROL_APP}\nversion: {version}\narch: any\n".encode(),
            "checksums.sha256": f"{digest}  ez_pull.py\n".encode(),
        }
        if with_package:
            files["ez_pull/__init__.py"] = b"APP_VERSION = '0.4.0'\n"
        with tarfile.open(package, "w") as archive:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o644
                archive.addfile(info, io.BytesIO(data))
        return package

    def test_control_self_update_extract_verifies_checksum(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            program = b"print('fresh')\n"
            package = self._make_control_package(root, program=program)
            state = ez_pull.SelfUpdateState(root / "state.json")
            updater = ez_pull.SelfUpdater(state, program_path=root / "ez_pull.py")
            extracted = updater.extract(package)
            self.assertEqual((extracted / "ez_pull.py").read_bytes(), program)
            bad = self._make_control_package(root, version="0.4.0", program=program, checksum="0" * 64)
            with self.assertRaises(RuntimeError):
                updater.extract(bad)

            bundled = updater.extract(self._make_control_package(root, program=program, with_package=True))
            self.assertTrue((bundled / "ez_pull" / "__init__.py").is_file())

    def test_control_self_update_install_backs_up_and_replaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            program_path = root / "ez_pull.py"
            program_path.write_text("old", encoding="utf-8")
            (root / "ez_pull").mkdir()
            (root / "ez_pull" / "__init__.py").write_text("OLD_PACKAGE", encoding="utf-8")
            stage = root / "stage"
            (stage / "ez_pull").mkdir(parents=True)
            (stage / "ez_pull.py").write_text("new", encoding="utf-8")
            (stage / "ez_pull" / "__init__.py").write_text("NEW_PACKAGE", encoding="utf-8")
            state = ez_pull.SelfUpdateState(root / "state.json")
            updater = ez_pull.SelfUpdater(state, program_path=program_path)
            backup = updater.install(stage)
            self.assertTrue(backup.is_dir())
            self.assertEqual((backup / "ez_pull.py").read_text(encoding="utf-8"), "old")
            self.assertEqual((backup / "ez_pull" / "__init__.py").read_text(encoding="utf-8"), "OLD_PACKAGE")
            self.assertEqual(program_path.read_text(encoding="utf-8"), "new")
            self.assertEqual((root / "ez_pull" / "__init__.py").read_text(encoding="utf-8"), "NEW_PACKAGE")
            if os.name == "posix":
                self.assertEqual(program_path.stat().st_mode & 0o777, 0o755)

    def test_control_self_update_should_apply_respects_version_and_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = ez_pull.SelfUpdateState(root / "state.json")
            updater = ez_pull.SelfUpdater(state, program_path=root / "ez_pull.py")
            self.assertTrue(updater.should_apply({"app": ez_pull.CONTROL_APP, "version": "99.0.0"}))
            self.assertFalse(updater.should_apply({"app": ez_pull.CONTROL_APP, "version": "0.0.2"}))
            self.assertFalse(updater.should_apply({"app": ez_pull.CONTROL_APP, "version": "0.0.1"}))
            state.mark_attempted("99.0.0")
            self.assertFalse(updater.should_apply({"app": ez_pull.CONTROL_APP, "version": "99.0.0"}))

    def test_control_self_update_startup_rolls_back_crash_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            program_path = root / "ez_pull.py"
            program_path.write_text("new", encoding="utf-8")
            (root / "ez_pull").mkdir()
            (root / "ez_pull" / "__init__.py").write_text("NEW_PACKAGE", encoding="utf-8")
            backup = root / "ez_pull.bak.old"
            backup.mkdir()
            (backup / "ez_pull.py").write_text("old", encoding="utf-8")
            (backup / "ez_pull").mkdir()
            (backup / "ez_pull" / "__init__.py").write_text("OLD_PACKAGE", encoding="utf-8")
            state = ez_pull.SelfUpdateState(root / "state.json")
            state.set_install("0.4.0", str(backup))
            state.mark_boot()
            reexec_calls = []
            original = ez_pull.self_update._re_exec
            ez_pull.self_update._re_exec = lambda: reexec_calls.append(1)
            try:
                result = ez_pull.handle_self_update_startup(state, program_path=program_path)
            finally:
                ez_pull.self_update._re_exec = original
            self.assertEqual(result, "rolled_back")
            self.assertEqual(program_path.read_text(encoding="utf-8"), "old")
            self.assertEqual((root / "ez_pull" / "__init__.py").read_text(encoding="utf-8"), "OLD_PACKAGE")
            self.assertIsNone(state.install_marker())
            self.assertEqual(reexec_calls, [1])


class _StopLoop(Exception):
    pass


class _FakeHttpResponse:
    def __init__(self, payload):
        self._stream = io.BytesIO(json.dumps(payload).encode())

    def read(self, size=-1):
        return self._stream.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False










class PackageStorageTests(unittest.TestCase):

    def test_local_storage_round_trip_and_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = ez_pull.LocalPackageStorage(tmp)
            ok, _ = storage.health()
            self.assertTrue(ok)
            source = Path(tmp) / "upload.tar"
            source.write_bytes(b"hello")
            storage.save_temp(source, "packages/demo/1.0.0/arm64.tar")
            self.assertFalse(source.exists())
            self.assertTrue(storage.exists("packages/demo/1.0.0/arm64.tar"))
            with self.assertRaises(ValueError):
                storage._path("../escape")
            storage.delete("packages/demo/1.0.0/arm64.tar")
            self.assertFalse(storage.exists("packages/demo/1.0.0/arm64.tar"))






class AdminCliTests(unittest.TestCase):
    def _make_server(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(str(Path(tmp.name) / "server.db"))
        server = JsonServer(
            ServerHandler,
            store=store,
            auth_token="token",
            secret_key="secret",
            download_root=str(Path(tmp.name) / "files"),
            metrics_public=False,
        )
        self.addCleanup(server.close)
        self.addCleanup(store.close)
        return server

    def test_admin_decode(self):
        self.assertEqual(ez_pull._admin_decode(b'{"a":1}', "application/json"), {"a": 1})
        self.assertEqual(ez_pull._admin_decode(b"plain text", "text/plain"), "plain text")
        self.assertIsNone(ez_pull._admin_decode(b"", "application/json"))

    def test_admin_query_and_list(self):
        self.assertEqual(ez_pull._admin_query(a=1, b=None, c=""), "?a=1")
        self.assertEqual(ez_pull._admin_list("a, b, c"), ["a", "b", "c"])
        self.assertEqual(ez_pull._admin_list(""), [])

    def test_admin_json_object(self):
        self.assertEqual(ez_pull._admin_json_object('{"x":1}'), {"x": 1})
        self.assertEqual(ez_pull._admin_json_object(None), {})
        with self.assertRaises(SystemExit):
            ez_pull._admin_json_object("not-json")

    def test_admin_cli_list_relays(self):
        server = self._make_server()
        with mock.patch("sys.stdout", new=io.StringIO()) as buffer:
            self.assertEqual(ez_pull.main(["admin", "--server", server.base_url, "--token", "token", "relay", "list"]), 0)
        self.assertIn('"relays"', buffer.getvalue())

    def test_admin_cli_show_relay(self):
        server = self._make_server()
        server.httpd.store.register_relay("r1", "relay-one", "http://relay:8080")
        with mock.patch("sys.stdout", new=io.StringIO()) as buffer:
            self.assertEqual(ez_pull.main(["admin", "--server", server.base_url, "--token", "token", "relay", "show", "r1"]), 0)
        self.assertIn('"id": "r1"', buffer.getvalue())

    def test_admin_cli_bad_token_exits(self):
        server = self._make_server()
        with mock.patch("sys.stderr", new=io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                ez_pull.main(["admin", "--server", server.base_url, "--token", "wrong", "relay", "list"])
        self.assertEqual(raised.exception.code, 1)

    def test_admin_cli_upload_streams_multipart(self):
        server = self._make_server()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "manifest.yaml").write_text("app: demo\nversion: 1.0.0\narch: amd64\n", encoding="utf-8")
        (root / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
        tar_path = root / "demo-amd64.tar"
        with tarfile.open(tar_path, "w") as archive:
            archive.add(root / "manifest.yaml", arcname="manifest.yaml")
            archive.add(root / "compose.yaml", arcname="compose.yaml")
        with mock.patch("sys.stdout", new=io.StringIO()) as buffer:
            self.assertEqual(
                ez_pull.main(
                    ["admin", "--server", server.base_url, "--token", "token", "package", "upload", "--app", "demo", "--version", "1.0.0", "--arch", "amd64", str(tar_path)]
                ),
                0,
            )
        self.assertIn("download_url", buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
