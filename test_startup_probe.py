# -*- coding: utf-8 -*-
"""Startup port probe: never mistake another local proxy for this gateway."""
import json
import socket
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import trae_proxy as P


class Health(BaseHTTPRequestHandler):
    payload = {}
    server_header = None
    status = 200

    def version_string(self):
        return self.server_header or BaseHTTPRequestHandler.version_string(self)

    def do_GET(self):
        body = json.dumps(self.payload).encode()
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class StartupProbe(unittest.TestCase):
    def serve(self, payload, status=200, server_header=None):
        handler = type("H", (Health,), {"payload": payload, "status": status,
                                        "server_header": server_header})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def test_only_our_health_payload_counts_as_self(self):
        self.assertEqual(P.gateway_health_state(
            {"service": "trae2api-hub", "accounts": 2, "version": "1.8.0"}), "self")
        for foreign in ({"ok": True, "accounts": 1}, {"service": "wb-proxy", "accounts": 1},
                        {"service": "trae2api-hub"}, {"service": "trae2api-hub", "accounts": "2"},
                        {"service": "trae2api-hub", "accounts": True}, None, []):
            with self.subTest(foreign=foreign):
                self.assertEqual(P.gateway_health_state(foreign), "foreign")

    def test_other_proxy_on_the_port_is_reported_by_name(self):
        port = self.serve({"ok": True, "accounts": 1, "realm": "intl"},
                          server_header="wb-proxy/2.1.3 Python/3.13.14")
        state, payload = P.probe_existing_gateway("127.0.0.1", port)
        self.assertEqual(state, "foreign")
        self.assertIn("wb-proxy", payload["service"])

    def test_our_gateway_is_recognized_and_missing_port_is_absent(self):
        port = self.serve({"service": "trae2api-hub", "accounts": 2,
                           "version": "1.8.0", "uid": "fixture", "domain": "cn"})
        state, payload = P.probe_existing_gateway("127.0.0.1", port)
        self.assertEqual((state, payload["accounts"]), ("self", 2))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            closed = probe.getsockname()[1]
        self.assertEqual(P.probe_existing_gateway("127.0.0.1", closed), ("absent", None))

    def test_http_error_from_another_service_still_means_occupied(self):
        port = self.serve({"detail": "not found"}, status=404)
        state, payload = P.probe_existing_gateway("127.0.0.1", port)
        self.assertEqual(state, "foreign")
        self.assertIn("404", payload["service"])


if __name__ == "__main__":
    unittest.main()
