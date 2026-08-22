#!/usr/bin/env python3
"""Authenticated Runpod edge for the loopback-only 9miho local service.

The Runpod HTTP proxy is public. This process is the only exposed port; raw
ComfyUI and miho-localsvc stay on loopback. It forwards the asynchronous v1
job API, preserves Range requests for large artifacts, persists active job IDs
on the Pod volume, and asks Runpod to stop this Pod only after the durable set,
HTTP transfers, and idle window are all empty.

Standard-library only so the security boundary does not depend on a mutable
web framework environment in the GPU image.
"""
from __future__ import annotations

import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import ssl
import sys
import threading
import time
from typing import Any
from urllib.parse import urlsplit

TERMINAL = frozenset({"completed", "failed", "cancelled"})
HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
MAX_JSON_CAPTURE = 1024 * 1024
MAX_REQUEST_BYTES = 512 * 1024 * 1024


class Config:
    def __init__(self) -> None:
        self.token = os.environ.get("MIHO_CONTROLLER_TOKEN", "").strip()
        if len(self.token) < 24:
            raise RuntimeError("MIHO_CONTROLLER_TOKEN is missing or too short")
        raw_upstream = os.environ.get(
            "MIHO_LOCALSVC_URL", "http://127.0.0.1:9807"
        ).rstrip("/")
        parsed = urlsplit(raw_upstream)
        if (
            parsed.scheme != "http"
            or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise RuntimeError("MIHO_LOCALSVC_URL must be a loopback HTTP URL")
        self.upstream_host = parsed.hostname or "127.0.0.1"
        self.upstream_port = parsed.port or 80
        self.listen_host = os.environ.get("MIHO_CONTROLLER_HOST", "0.0.0.0")
        self.listen_port = int(os.environ.get("MIHO_CONTROLLER_PORT", "9808"))
        self.idle_seconds = int(
            os.environ.get("MIHO_IDLE_TIMEOUT_SECONDS", "900")
        )
        if not 300 <= self.idle_seconds <= 7200:
            raise RuntimeError("MIHO_IDLE_TIMEOUT_SECONDS must be 300-7200")
        self.max_runtime_seconds = int(
            os.environ.get("MIHO_MAX_RUNTIME_SECONDS", "21600")
        )
        if not 1800 <= self.max_runtime_seconds <= 86400:
            raise RuntimeError("MIHO_MAX_RUNTIME_SECONDS must be 1800-86400")
        self.state_path = Path(
            os.environ.get(
                "MIHO_CONTROLLER_STATE",
                "/workspace/9miho/controller/active-jobs.json",
            )
        )
        self.pod_id = os.environ.get("RUNPOD_POD_ID", "").strip()
        self.runpod_api_key = os.environ.get("RUNPOD_API_KEY", "").strip()
        self.self_stop = os.environ.get("MIHO_RUNPOD_SELF_STOP", "1") == "1"


class State:
    def __init__(self, path: Path, idle_seconds: int) -> None:
        self.path = path
        self.idle_seconds = idle_seconds
        self.lock = threading.RLock()
        self.active_jobs: set[str] = set()
        self.inflight = 0
        self.last_activity = time.monotonic()
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            jobs = raw.get("active_jobs", []) if isinstance(raw, dict) else []
            self.active_jobs = {
                item for item in jobs if isinstance(item, str) and item
            }
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError):
            # Corrupt state must bias toward staying up, not silently stop a
            # possibly active render. The sentinel prevents idle shutdown.
            self.active_jobs = {"__state_recovery_required__"}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(
            json.dumps({"active_jobs": sorted(self.active_jobs)}) + "\n",
            encoding="utf-8",
        )
        os.replace(temp, self.path)

    def begin(self) -> None:
        with self.lock:
            self.inflight += 1
            self.last_activity = time.monotonic()

    def end(self) -> None:
        with self.lock:
            self.inflight = max(0, self.inflight - 1)
            self.last_activity = time.monotonic()

    def observe(self, job_id: str, status: str) -> None:
        if not job_id:
            return
        with self.lock:
            if status in TERMINAL:
                self.active_jobs.discard(job_id)
            else:
                self.active_jobs.add(job_id)
            self.last_activity = time.monotonic()
            self._save()

    def remove(self, job_id: str) -> None:
        with self.lock:
            self.active_jobs.discard(job_id)
            self.last_activity = time.monotonic()
            self._save()

    def can_stop(self, now: float | None = None) -> bool:
        with self.lock:
            current = time.monotonic() if now is None else now
            return (
                not self.active_jobs
                and self.inflight == 0
                and current - self.last_activity >= self.idle_seconds
            )


class ControllerServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], config: Config, state: State):
        super().__init__(address, Handler)
        self.config = config
        self.state = state


class Handler(BaseHTTPRequestHandler):
    server: ControllerServer
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"controller: {self.address_string()} {fmt % args}", flush=True)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/v1/health":
            self._health()
            return
        self._proxy()

    def do_POST(self) -> None:  # noqa: N802
        self._proxy()

    def do_DELETE(self) -> None:  # noqa: N802
        self._proxy()

    def _json_error(self, status: int, message: str) -> None:
        body = json.dumps({"error": {"message": message}}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _authorized(self) -> bool:
        supplied = self.headers.get("Authorization", "")
        expected = f"Bearer {self.server.config.token}"
        return hmac.compare_digest(supplied, expected)

    def _connection(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection(
            self.server.config.upstream_host,
            self.server.config.upstream_port,
            timeout=120,
        )

    def _health(self) -> None:
        connection = self._connection()
        try:
            connection.request("GET", "/healthz")
            response = connection.getresponse()
            raw = response.read(MAX_JSON_CAPTURE + 1)
            payload = json.loads(raw) if len(raw) <= MAX_JSON_CAPTURE else None
            healthy = (
                response.status == 200
                and isinstance(payload, dict)
                and payload.get("status") == "ok"
                and payload.get("service") == "miho-localsvc"
            )
        except (OSError, ValueError, json.JSONDecodeError):
            healthy = False
        finally:
            connection.close()
        if not healthy:
            self._json_error(503, "local inference service is not ready")
            return
        body = b'{"status":"ok"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _proxy(self) -> None:
        if not self.path.startswith("/v1/"):
            self._json_error(404, "route not found")
            return
        if not self._authorized():
            self._json_error(401, "invalid access token")
            return
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except ValueError:
            self._json_error(400, "invalid Content-Length")
            return
        if length < 0 or length > MAX_REQUEST_BYTES:
            self._json_error(413, "request body is too large")
            return
        if self.headers.get("Transfer-Encoding"):
            self._json_error(411, "chunked request bodies are not supported")
            return

        self.server.state.begin()
        connection = self._connection()
        try:
            connection.putrequest(self.command, self.path, skip_host=True)
            connection.putheader(
                "Host",
                f"{self.server.config.upstream_host}:{self.server.config.upstream_port}",
            )
            for key, value in self.headers.items():
                if key.lower() not in HOP_HEADERS | {"host", "authorization"}:
                    connection.putheader(key, value)
            connection.endheaders()
            remaining = length
            while remaining:
                chunk = self.rfile.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ConnectionError("request body ended early")
                connection.send(chunk)
                remaining -= len(chunk)

            upstream = connection.getresponse()
            content_type = upstream.getheader("Content-Type", "")
            content_length = upstream.getheader("Content-Length")
            capture = (
                "application/json" in content_type
                and content_length is not None
                and int(content_length) <= MAX_JSON_CAPTURE
                and "/content" not in self.path
            )
            captured = upstream.read() if capture else None
            self.send_response(upstream.status, upstream.reason)
            for key, value in upstream.getheaders():
                if key.lower() not in HOP_HEADERS:
                    self.send_header(key, value)
            self.end_headers()
            if captured is not None:
                # Publish lifecycle state before the client can observe the
                # response body and immediately issue the next poll.
                self._observe_response(upstream.status, captured)
                self.wfile.write(captured)
            else:
                while True:
                    chunk = upstream.read(1024 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.server.state.last_activity = time.monotonic()
                self._observe_response(upstream.status, None)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            if not self.wfile.closed:
                try:
                    self._json_error(502, f"local inference proxy failed: {type(exc).__name__}")
                except OSError:
                    pass
        finally:
            connection.close()
            self.server.state.end()

    def _observe_response(self, status_code: int, captured: bytes | None) -> None:
        path = urlsplit(self.path).path
        parts = [part for part in path.split("/") if part]
        if self.command == "DELETE" and len(parts) >= 3 and parts[:2] == ["v1", "videos"]:
            if status_code < 500:
                self.server.state.remove(parts[2])
            return
        if captured is None or not 200 <= status_code < 300:
            return
        try:
            payload = json.loads(captured)
        except json.JSONDecodeError:
            return
        if not isinstance(payload, dict):
            return
        if self.command == "POST" and parts == ["v1", "videos"]:
            self.server.state.observe(
                str(payload.get("id") or ""), str(payload.get("status") or "queued")
            )
        elif self.command == "GET" and len(parts) == 3 and parts[:2] == ["v1", "videos"]:
            self.server.state.observe(parts[2], str(payload.get("status") or "queued"))


def _poll_job(config: Config, job_id: str) -> str | None:
    connection = http.client.HTTPConnection(
        config.upstream_host, config.upstream_port, timeout=20
    )
    try:
        connection.request("GET", f"/v1/videos/{job_id}")
        response = connection.getresponse()
        raw = response.read(MAX_JSON_CAPTURE + 1)
        if response.status == 404:
            return "cancelled"
        if response.status != 200 or len(raw) > MAX_JSON_CAPTURE:
            return None
        payload = json.loads(raw)
        return str(payload.get("status") or "") if isinstance(payload, dict) else None
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    finally:
        connection.close()


def _stop_pod(config: Config) -> bool:
    if not config.pod_id or not config.runpod_api_key:
        return False
    connection = http.client.HTTPSConnection(
        "rest.runpod.io", 443, timeout=30, context=ssl.create_default_context()
    )
    try:
        path = f"/v1/pods/{config.pod_id}/stop"
        connection.request(
            "POST",
            path,
            headers={"Authorization": f"Bearer {config.runpod_api_key}"},
        )
        response = connection.getresponse()
        response.read()
        return 200 <= response.status < 300
    except OSError:
        return False
    finally:
        connection.close()


def watchdog(config: Config, state: State) -> None:
    started_at = time.monotonic()
    while True:
        time.sleep(15)
        with state.lock:
            jobs = tuple(state.active_jobs)
        for job_id in jobs:
            if job_id == "__state_recovery_required__":
                continue
            status = _poll_job(config, job_id)
            if status:
                state.observe(job_id, status)
        hard_limit_reached = (
            time.monotonic() - started_at >= config.max_runtime_seconds
        )
        if config.self_stop and (hard_limit_reached or state.can_stop()):
            reason = (
                "hard runtime limit reached"
                if hard_limit_reached
                else "idle contract satisfied"
            )
            print(f"controller: {reason}; requesting Pod stop", flush=True)
            if _stop_pod(config):
                return
            # Retry later, but don't hammer the control plane every 15s.
            with state.lock:
                state.last_activity = time.monotonic()


def main() -> int:
    try:
        config = Config()
        state = State(config.state_path, config.idle_seconds)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"controller configuration error: {exc}", file=sys.stderr)
        return 2
    server = ControllerServer((config.listen_host, config.listen_port), config, state)
    threading.Thread(target=watchdog, args=(config, state), daemon=True).start()
    print(
        f"controller: listening on {config.listen_host}:{server.server_port}; "
        f"upstream {config.upstream_host}:{config.upstream_port}",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
