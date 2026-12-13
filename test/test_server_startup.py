import unittest
from pathlib import Path
from unittest import mock

from ez_pull import build_parser, commands


class ServerStartupTests(unittest.TestCase):
    def test_compose_injects_core_secrets_and_has_no_saas_settings(self):
        root = Path(__file__).resolve().parents[1]
        compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
        for name in ("EZ_PULL_TOKEN", "EZ_PULL_SECRET_KEY"):
            self.assertIn(f"{name}:", compose)
        for removed in ("IDENTITY", "WEARABLE", "OTA_TOKEN", "S3_", "LICENSE", "MODEL_KEY"):
            with self.subTest(removed=removed):
                self.assertNotIn(removed, compose)

    def test_run_server_creates_http_server_and_closes_resources(self):
        args = build_parser().parse_args([
            "server", "--db", ":memory:", "--host", "127.0.0.1", "--port", "0",
        ])
        with mock.patch.object(commands, "Store") as store_class, \
                mock.patch("http.server.ThreadingHTTPServer") as server_class, \
                mock.patch.object(commands, "build_package_storage") as storage_class, \
                mock.patch.object(commands.threading, "Thread"):
            commands.run_server(args)
        server_class.assert_called_once_with(("127.0.0.1", 0), commands.ServerHandler)
        server_class.return_value.serve_forever.assert_called_once_with()
        server_class.return_value.server_close.assert_called_once_with()
        store_class.return_value.close.assert_called_once_with()
        storage_class.assert_called_once_with(args.files)


if __name__ == "__main__":
    unittest.main()
