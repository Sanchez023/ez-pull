from __future__ import annotations

import http.server

from .auth import AuthMixin

class EdgeHandler(AuthMixin, http.server.BaseHTTPRequestHandler):
    server_version = "EzPullEdge/0.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.info("edge %s - %s", self.address_string(), fmt % args)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self.send_json(200, {"ok": True, "role": "edge", "id": self.server.edge_id})
        else:
            self.send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if not self.require_auth():
            return
        if self.path == "/edge/v1/poll":
            self.send_json(200, {"desired": self.server.desired, "commands": []})
        else:
            self.send_json(404, {"error": "not found"})


class EdgeHTTPServer(http.server.ThreadingHTTPServer):
    def __init__(self, addr: tuple, handler, edge_id: str, token: str):
        super().__init__(addr, handler)
        self.edge_id = edge_id
        self.auth_token = token
        self.desired: list[dict] = []



