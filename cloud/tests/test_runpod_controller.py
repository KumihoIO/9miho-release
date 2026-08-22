from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest

RUNPOD = Path(__file__).resolve().parents[1] / "runpod"
sys.path.insert(0, str(RUNPOD))

from controller import Config, ControllerServer, State  # noqa: E402


ARTIFACT = b"0123456789abcdefghijklmnopqrstuvwxyz"


class FakeLocalService(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, _format, *_args):
        pass

    def _send_json(self, status: int, value: dict) -> None:
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.path == "/healthz":
            self._send_json(
                200,
                {"status": "ok", "service": "miho-localsvc", "engine": "fake"},
            )
            return
        if self.path == "/v1/videos/job-1":
            self._send_json(200, {"id": "job-1", "status": "completed"})
            return
        if self.path == "/v1/videos/job-1/content":
            raw = self.headers.get("Range", "")
            self.server.observed_range = raw
            self.server.observed_if_range = self.headers.get("If-Range", "")
            start, end = [int(value) for value in raw[6:].split("-", 1)]
            end = min(end, len(ARTIFACT) - 1)
            body = ARTIFACT[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(ARTIFACT)}")
            self.send_header("ETag", '"artifact-v1"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self._send_json(404, {"error": {"message": "missing"}})

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.observed_body = body
        self._send_json(202, {"id": "job-1", "status": "queued"})

    def do_DELETE(self):  # noqa: N802
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()


class ControllerContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.local = ThreadingHTTPServer(("127.0.0.1", 0), FakeLocalService)
        self.local_thread = threading.Thread(
            target=self.local.serve_forever, daemon=True
        )
        self.local_thread.start()
        self.config = SimpleNamespace(
            token="controller-token-at-least-24-bytes",
            upstream_host="127.0.0.1",
            upstream_port=self.local.server_port,
        )
        self.state = State(Path(self.temp.name) / "state.json", idle_seconds=300)
        self.controller = ControllerServer(("127.0.0.1", 0), self.config, self.state)
        self.controller_thread = threading.Thread(
            target=self.controller.serve_forever, daemon=True
        )
        self.controller_thread.start()

    def tearDown(self) -> None:
        self.controller.shutdown()
        self.controller.server_close()
        self.local.shutdown()
        self.local.server_close()
        self.temp.cleanup()

    def request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.controller.server_port, timeout=5
        )
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        payload = response.read()
        result = response.status, dict(response.getheaders()), payload
        connection.close()
        return result

    def test_health_is_narrow_and_job_routes_require_bearer(self) -> None:
        status, _headers, body = self.request("GET", "/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"status": "ok"})

        status, _headers, body = self.request("POST", "/v1/videos", body=b"{}")
        self.assertEqual(status, 401)
        self.assertNotIn(b"controller-token", body)

    def test_async_job_state_is_persisted_and_terminal_poll_clears_it(self) -> None:
        auth = {"Authorization": "Bearer controller-token-at-least-24-bytes"}
        status, _headers, body = self.request(
            "POST", "/v1/videos", body=b'{"model":"test"}', headers=auth
        )
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)["id"], "job-1")
        self.assertEqual(self.state.active_jobs, {"job-1"})
        self.assertEqual(self.local.observed_body, b'{"model":"test"}')

        status, _headers, _body = self.request(
            "GET", "/v1/videos/job-1", headers=auth
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.state.active_jobs, set())
        persisted = json.loads((Path(self.temp.name) / "state.json").read_text())
        self.assertEqual(persisted, {"active_jobs": []})

    def test_range_header_and_content_range_are_preserved(self) -> None:
        auth = {
            "Authorization": "Bearer controller-token-at-least-24-bytes",
            "Range": "bytes=8-15",
            "If-Range": '"artifact-v1"',
        }
        status, headers, body = self.request(
            "GET", "/v1/videos/job-1/content", headers=auth
        )
        self.assertEqual(status, 206)
        self.assertEqual(body, ARTIFACT[8:16])
        self.assertEqual(headers["Content-Range"], f"bytes 8-15/{len(ARTIFACT)}")
        self.assertEqual(headers["ETag"], '"artifact-v1"')
        self.assertEqual(self.local.observed_range, "bytes=8-15")
        self.assertEqual(self.local.observed_if_range, '"artifact-v1"')

    def test_idle_stop_requires_no_jobs_and_no_transfers(self) -> None:
        now = time.monotonic()
        self.state.last_activity = now - 301
        self.assertTrue(self.state.can_stop(now))
        self.state.observe("job-1", "queued")
        self.assertFalse(self.state.can_stop(now + 1000))
        self.state.observe("job-1", "failed")
        self.state.begin()
        self.assertFalse(self.state.can_stop(time.monotonic() + 1000))
        self.state.end()

    def test_hard_runtime_limit_is_bounded(self) -> None:
        old = dict(os.environ)
        try:
            os.environ.update(
                {
                    "MIHO_CONTROLLER_TOKEN": "controller-token-at-least-24-bytes",
                    "MIHO_MAX_RUNTIME_SECONDS": "21600",
                }
            )
            self.assertEqual(Config().max_runtime_seconds, 21600)
            os.environ["MIHO_MAX_RUNTIME_SECONDS"] = "120"
            with self.assertRaisesRegex(RuntimeError, "1800-86400"):
                Config()
        finally:
            os.environ.clear()
            os.environ.update(old)


if __name__ == "__main__":
    unittest.main()
