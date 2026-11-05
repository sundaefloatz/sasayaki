"""Model discovery against synthetic loopback endpoints; no models, media or credentials."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from auth_gateway import decide
from sasa_auth import Identity

PWSH = shutil.which("pwsh")
HELPER = str(ROOT / "model_discovery.ps1").replace("'", "''")


class FakeModels(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    requests = []

    def log_message(self, *_):
        pass

    def do_GET(self):
        type(self).requests.append((self.command, self.path, dict(self.headers)))
        if self.path.startswith("/slow/"):
            time.sleep(.7)
        if self.path.startswith("/redirect/"):
            self.send_response(302)
            self.send_header("Location", "/v1/models")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path.startswith("/auth/"):
            status, body = 401, b'{"secret":"do not echo upstream content"}'
        elif self.path.startswith(("/oversize/", "/unknown-size/")):
            status, body = 200, b" " * (1048576 + 1)
        elif self.path.startswith("/invalid/"):
            status, body = 200, b'{"models":["not OpenAI shape"]}'
        elif self.path.startswith("/badjson/"):
            status, body = 200, b"<html>wrong endpoint</html>"
        elif self.path.startswith("/empty/"):
            status, body = 200, b'{"data":[]}'
        elif self.path.startswith("/many/"):
            status, body = 200, json.dumps({"data": [{"id": f"model-{i:04}"} for i in range(600)]}).encode()
        else:
            status, body = 200, json.dumps({"data": [{"id": "z-model"}, {"id": "a-model"}, {"id": "z-model"}, {"id": 12}, {"id": "bad\nmodel"}]}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if not self.path.startswith("/unknown-size/"):
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


@unittest.skipUnless(PWSH, "PowerShell 7 required")
class ModelDiscoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeModels)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def invoke(self, endpoint, timeout=1500):
        script = f". '{HELPER}'; $o=[Console]::In.ReadToEnd()|ConvertFrom-Json; Invoke-ModelDiscovery -Endpoint $o.endpoint -TimeoutMs $o.timeout | ConvertTo-Json -Depth 8 -Compress"
        result = subprocess.run([PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
                                input=json.dumps({"endpoint": endpoint, "timeout": timeout}),
                                text=True, capture_output=True, timeout=12, check=True)
        self.assertEqual(result.stderr.strip(), "", result.stderr)
        return json.loads(result.stdout)

    def test_root_and_explicit_models_urls_normalize_and_only_get_metadata(self):
        for suffix in ("", "/v1/", "/v1/models"):
            result = self.invoke(self.base + suffix)
            self.assertEqual(result["StatusCode"], 200)
            self.assertEqual(result["Payload"]["models"], ["a-model", "z-model"])
            self.assertEqual(result["Payload"]["endpoint"], self.base + "/v1")
            method, path, headers = FakeModels.requests[-1]
            self.assertEqual((method, path), ("GET", "/v1/models"))
            self.assertNotIn("Authorization", headers)
            self.assertNotIn("Cookie", headers)

    def test_invalid_addresses_never_make_request(self):
        before = len(FakeModels.requests)
        for endpoint in ("", "file:///etc/passwd", "ftp://localhost/", "http://name:secret@localhost/v1", "http://localhost/v1?key=secret", "http://localhost/v1#hash", "http://localhost/\nfoo"):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.invoke(endpoint)["StatusCode"], 400)
        self.assertEqual(len(FakeModels.requests), before)

    def test_redirect_is_not_followed(self):
        before = len(FakeModels.requests)
        result = self.invoke(self.base + "/redirect/v1")
        self.assertEqual(result["Payload"]["upstreamStatus"], 302)
        self.assertEqual(len(FakeModels.requests), before + 1)

    def test_auth_failure_does_not_echo_upstream_body(self):
        result = self.invoke(self.base + "/auth/v1")
        self.assertEqual(result["Payload"]["upstreamStatus"], 401)
        self.assertNotIn("do not echo", json.dumps(result))

    def test_oversized_response_is_rejected(self):
        for prefix in ("oversize", "unknown-size"):
            result = self.invoke(self.base + "/" + prefix + "/v1")
            self.assertEqual(result["Payload"]["code"], "response_too_large")

    def test_invalid_schema_and_json_are_rejected(self):
        for prefix in ("invalid", "badjson"):
            self.assertEqual(self.invoke(self.base + "/" + prefix + "/v1")["Payload"]["code"], "invalid_model_list")

    def test_empty_models_is_a_connected_empty_endpoint(self):
        result = self.invoke(self.base + "/empty/v1")
        self.assertEqual(result["Payload"]["models"], [])
        self.assertEqual(result["Payload"]["count"], 0)
        self.assertTrue(result["Payload"]["ok"])

    def test_timeout_is_bounded(self):
        result = self.invoke(self.base + "/slow/v1", timeout=150)
        self.assertEqual(result["StatusCode"], 504)
        self.assertEqual(result["Payload"]["code"], "timeout")
        self.assertLess(result["Payload"]["elapsedMs"], 1500)

    def test_model_count_is_bounded(self):
        result = self.invoke(self.base + "/many/v1")
        self.assertEqual(result["Payload"]["count"], 512)
        self.assertTrue(result["Payload"]["truncated"])


class ModelDiscoveryAuthorizationTests(unittest.TestCase):
    def decision(self, identity, origin="http://fixture.test"):
        return decide("POST", "/settings/models", None, [("Host", "fixture.test"), ("Origin", origin)], identity)

    def test_admin_session_only_and_same_origin(self):
        admin = Identity(uid="a", username="fixture-admin", role="admin", kind="session", session_hash="test")
        user = Identity(uid="u", username="fixture-listener", role="user", kind="session", session_hash="test")
        self.assertEqual(self.decision(admin).action, "proxy")
        self.assertEqual(self.decision(user).status, 403)
        self.assertEqual(self.decision(None).status, 401)
        self.assertEqual(self.decision(admin, "http://different.test").status, 403)

    def test_worker_token_cannot_discover_arbitrary_endpoints(self):
        token = Identity(uid="a", username="fixture-admin", role="admin", kind="token", token_id="test", scopes=("POST /worker/",))
        self.assertEqual(self.decision(token).status, 403)


if __name__ == "__main__":
    unittest.main()
