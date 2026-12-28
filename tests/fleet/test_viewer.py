from __future__ import annotations

import ast
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VIEWER_PY = ROOT / "hordebash" / "fleet" / "viewer.py"
WEB_DIR = ROOT / "hordebash" / "fleet" / "web"

EXPECTED_SECURITY_HEADERS = {
    "cache-control": "no-store",
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "content-security-policy": (
        "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
    "cross-origin-resource-policy": "same-origin",
}

SAMPLE_SNAPSHOT = {
    "schema": 1,
    "generation": 42,
    "observed_at": "2026-12-21T14:20:00Z",
    "published_at": "2026-12-21T14:20:01Z",
    "complete": True,
    "runs": [
        {
            "id": "R07",
            "mode": "build",
            "phase": "building",
            "plan": 1,
            "version": 3,
            "release": "released",
            "reviewer": "P01",
            "counts": {"sessions": 5, "active": 3, "in_review": 1, "on_hold": 1},
            "last_event_at": "2026-12-21T14:19:59Z",
        }
    ],
    "sessions": [
        {
            "id": "M01",
            "run": "R07",
            "parent": None,
            "role": "manager",
            "can_start": True,
            "reviewer": None,
            "attempt": 1,
            "client": "claude-code",
            "model": "Opus 5.6",
            "selection": "named",
            "effort": "high",
            "model_status": "confirmed",
            "account": "C02",
            "workflow": "idle",
            "runtime": "idle",
            "active_at": "2026-12-21T14:09:10Z",
            "heartbeat_at": "2026-12-21T14:19:50Z",
        },
        {
            "id": "W02",
            "run": "R07",
            "parent": "M01",
            "role": "worker",
            "can_start": True,
            "reviewer": "P01",
            "attempt": 2,
            "client": "claude-code",
            "model": "Sonnet 5.6",
            "selection": "named",
            "effort": "xhigh",
            "model_status": "confirmed",
            "account": "C02",
            "workflow": "working",
            "runtime": "active",
            "active_at": "2026-12-21T14:19:58Z",
            "heartbeat_at": "2026-12-21T14:19:59Z",
        },
    ],
    "accounts": [
        {
            "alias": "C01",
            "email": None,
            "provider": "claude-code",
            "availability": "benched",
            "active_turns": 0,
            "bench_reason": "usage_limit",
            "bench_until": "2026-12-21T15:00:00Z",
            "estimate": False,
            "windows": [
                {"scope": "5h", "used": 1.0, "resets_at": "2026-12-21T15:00:00Z"},
                {"scope": "weekly", "used": 0.76, "resets_at": "2026-12-24T00:00:00Z"},
            ],
            "sample_source": "client_event",
            "sample_age_s": 240,
        },
        {
            "alias": "C02",
            "email": None,
            "provider": "claude-code",
            "availability": "available",
            "active_turns": 1,
            "bench_reason": None,
            "bench_until": None,
            "estimate": False,
            "windows": [
                {"scope": "5h", "used": 0.44, "resets_at": "2026-12-21T17:00:00Z"},
                {"scope": "weekly", "used": 0.61, "resets_at": "2026-12-23T09:00:00Z"},
            ],
            "sample_source": "client_event",
            "sample_age_s": 60,
        },
    ],
    "events": [
        {
            "seq": 118,
            "at": "2026-12-21T14:16:09Z",
            "run": "R07",
            "action": "account_switched",
            "subjects": ["W02"],
            "from_account": "C01",
            "to_account": "C02",
            "retained_changes": True,
            "version": 3,
            "round": 1,
        }
    ],
}


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def raw_socket_request(port: int, raw_bytes: bytes) -> tuple[int, dict[str, str], bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(raw_bytes)
        sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return status, headers, body


def http_request(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.putrequest(method, path)
        for name, value in (headers or {}).items():
            conn.putheader(name, value)
        if body:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders()
        if body:
            conn.send(body)
        resp = conn.getresponse()
        payload = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, payload
    finally:
        conn.close()


def start_viewer(snapshot_dir: Path, port: int) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    proc = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-m",
            "hordebash.fleet",
            "view",
            "--snapshot-dir",
            str(snapshot_dir),
            "--port",
            str(port),
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate()
            raise AssertionError(f"viewer exited early ({proc.returncode}): {out}\n{err}")
        try:
            status, _, _ = http_request(port, "GET", "/")
            if status == 200:
                return proc
        except OSError:
            pass
        time.sleep(0.05)
    stop_viewer(proc)
    raise AssertionError("viewer did not become ready")


def stop_viewer(proc: subprocess.Popen) -> tuple[str, str]:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    out, err = proc.communicate()
    return out, err


class ViewerIsolationTests(unittest.TestCase):
    def test_viewer_uses_stdlib_only_and_no_store_sessions_server(self):
        source = VIEWER_PY.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(VIEWER_PY))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    imported.add(f".{node.module or ''}")
                elif node.module:
                    imported.add(node.module)
        forbidden = {"sqlite3", "mcp", "store", "sessions", "server", ".store", ".sessions", ".server"}
        for name in imported:
            top = name.split(".")[0]
            self.assertNotIn(name, forbidden)
            self.assertNotIn(top, {"sqlite3", "mcp", "factory"})
            if not name.startswith("."):
                self.assertIn(top, sys.stdlib_module_names)

    def test_web_assets_contain_no_innerhtml_or_external_urls(self):
        app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        index_html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        style_css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
        chart = [(WEB_DIR / name).read_text(encoding="utf-8") for name in ("map.js", "dots.js", "icons.js", "map.css")]
        for content in (app_js, *chart):
            self.assertNotIn("innerHTML", content)
        for content in (app_js, index_html, style_css, *chart):
            self.assertNotIn("http://", content)
            self.assertNotIn("https://", content)


class ViewerCLITests(unittest.TestCase):
    def test_non_loopback_host_exits_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "hordebash.fleet",
                    "view",
                    "--snapshot-dir",
                    tmp,
                    "--host",
                    "0.0.0.0",
                    "--port",
                    str(free_port()),
                ],
                cwd=ROOT,
                env={**os.environ, "PYTHONPATH": str(ROOT)},
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertIn("loopback", proc.stderr)

    def test_create_viewer_server_rejects_non_loopback(self):
        from hordebash.fleet.viewer import create_viewer_server

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                create_viewer_server(tmp, host="0.0.0.0", port=free_port())


class ViewerHTTPTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.snap_dir = Path(self._tmp.name).resolve()
        self.port = free_port()
        self.proc = start_viewer(self.snap_dir, self.port)

    def tearDown(self):
        stop_viewer(self.proc)

    def _assert_security_headers(self, headers: dict[str, str]) -> None:
        for name, expected in EXPECTED_SECURITY_HEADERS.items():
            self.assertEqual(headers.get(name), expected, f"header {name} mismatch")
        for name in headers:
            self.assertFalse(
                name.startswith("access-control-"),
                f"unexpected CORS header: {name}",
            )

    def test_root_and_fixed_assets_and_head(self):
        status, headers, body = http_request(self.port, "GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "text/html; charset=utf-8")
        self._assert_security_headers(headers)
        self.assertIn(b"/assets/app.js", body)
        self.assertIn(b"/assets/style.css", body)

        status_h, headers_h, body_h = http_request(self.port, "HEAD", "/")
        self.assertEqual(status_h, 200)
        self.assertEqual(body_h, b"")
        self.assertEqual(headers_h.get("content-length"), str(len(body)))
        self._assert_security_headers(headers_h)

        assets = [
            ("/assets/style.css", "text/css; charset=utf-8", "style.css"),
            ("/assets/app.js", "application/javascript; charset=utf-8", "app.js"),
            ("/assets/map.js", "application/javascript; charset=utf-8", "map.js"),
            ("/assets/dots.js", "application/javascript; charset=utf-8", "dots.js"),
            ("/assets/icons.js", "application/javascript; charset=utf-8", "icons.js"),
            ("/assets/map.css", "text/css; charset=utf-8", "map.css"),
            ("/assets/Zen-Light.woff2", "font/woff2", "Zen-Light.woff2"),
            ("/assets/Zen-Regular.woff2", "font/woff2", "Zen-Regular.woff2"),
            ("/assets/OFL-ZenKakuGothicNew.txt", "text/plain; charset=utf-8", "OFL-ZenKakuGothicNew.txt"),
        ]
        for route, ctype, filename in assets:
            expected_bytes = (WEB_DIR / filename).read_bytes()
            st, hdr, data = http_request(self.port, "GET", route)
            self.assertEqual(st, 200, route)
            self.assertEqual(hdr.get("content-type"), ctype, route)
            self.assertEqual(data, expected_bytes, route)
            self._assert_security_headers(hdr)

            st_h, hdr_h, data_h = http_request(self.port, "HEAD", route)
            self.assertEqual(st_h, 200, route)
            self.assertEqual(data_h, b"", route)
            self.assertEqual(hdr_h.get("content-length"), str(len(expected_bytes)))
            self._assert_security_headers(hdr_h)

    def test_snapshot_missing_503_then_present_200_and_head(self):
        st, hdr, body = http_request(self.port, "GET", "/v1/snapshot")
        self.assertEqual(st, 503)
        self.assertEqual(hdr.get("content-type"), "application/json")
        self._assert_security_headers(hdr)
        self.assertEqual(json.loads(body), {"error": "snapshot_unavailable"})

        st_h, hdr_h, body_h = http_request(self.port, "HEAD", "/v1/snapshot")
        self.assertEqual(st_h, 503)
        self.assertEqual(body_h, b"")
        self._assert_security_headers(hdr_h)

        snap_bytes = json.dumps(SAMPLE_SNAPSHOT).encode("utf-8")
        tmp_file = self.snap_dir / "snapshot.json.tmp"
        tmp_file.write_bytes(snap_bytes)
        tmp_file.replace(self.snap_dir / "snapshot.json")

        st2, hdr2, body2 = http_request(self.port, "GET", "/v1/snapshot")
        self.assertEqual(st2, 200)
        self.assertEqual(hdr2.get("content-type"), "application/json")
        self.assertEqual(body2, snap_bytes)
        self._assert_security_headers(hdr2)

        st2_h, hdr2_h, body2_h = http_request(self.port, "HEAD", "/v1/snapshot")
        self.assertEqual(st2_h, 200)
        self.assertEqual(body2_h, b"")
        self.assertEqual(hdr2_h.get("content-length"), str(len(snap_bytes)))
        self._assert_security_headers(hdr2_h)

    def test_unknown_paths_and_disallowed_methods(self):
        for path in ("/unknown", "/mcp", "/assets/index.html", "/assets/missing.js", "/v1/other"):
            st, hdr, body = http_request(self.port, "GET", path)
            self.assertEqual(st, 404, path)
            self._assert_security_headers(hdr)
            self.assertNotIn(path.encode("utf-8"), body)

        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"):
            st, hdr, body = http_request(self.port, method, "/v1/snapshot")
            self.assertEqual(st, 405, method)
            self.assertEqual(hdr.get("allow"), "GET, HEAD")
            self._assert_security_headers(hdr)
            self.assertNotIn(method.encode("utf-8"), body)

        st_custom, hdr_custom, body_custom = raw_socket_request(
            self.port,
            b"PROPFIND / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
        )
        self.assertEqual(st_custom, 405)
        self.assertEqual(hdr_custom.get("allow"), "GET, HEAD")
        self._assert_security_headers(hdr_custom)
        self.assertNotIn(b"PROPFIND", body_custom)

    def test_rejects_body_query_traversal_encoded_slashes_upgrade_override_and_no_echo(self):
        marker = b"SECRET_MARKER_XYZ_777"
        cases = [
            # Request with body
            (
                b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 21\r\n"
                b"Connection: close\r\n\r\n" + marker
            ),
            # Transfer-Encoding body
            (
                b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n"
                b"Connection: close\r\n\r\n0\r\n\r\n"
            ),
            # Query string
            b"GET /?q=" + marker + b" HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            b"GET /v1/snapshot?x=1 HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            # Traversal ..
            b"GET /assets/../index.html?" + marker + b" HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            b"GET /assets/.. HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            # Encoded slashes
            b"GET /assets%2fstyle.css HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            b"GET /assets%2Fstyle.css HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            b"GET /v1%2fsnapshot HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            b"GET /assets%5c" + marker + b" HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
            # Upgrade
            (
                b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: Upgrade\r\n"
                b"Upgrade: websocket\r\nX-Probe: " + marker + b"\r\n\r\n"
            ),
            # X-HTTP-Method-Override
            (
                b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                b"X-HTTP-Method-Override: DELETE\r\nConnection: close\r\n\r\n"
            ),
        ]
        for raw in cases:
            st, hdr, body = raw_socket_request(self.port, raw)
            self.assertIn(st, (400, 404, 405), f"unexpected status {st} for {raw!r}")
            self._assert_security_headers(hdr)
            self.assertNotIn(marker, body)
            for hval in hdr.values():
                self.assertNotIn(marker.decode("ascii"), hval)

    def test_access_log_omits_paths_and_clean_sigterm(self):
        secret_path = "/SECRET_PATH_991?SECRET_QUERY_992=1"
        st, _, _ = raw_socket_request(
            self.port,
            f"GET {secret_path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode(
                "ascii"
            ),
        )
        self.assertIn(st, (400, 404, 405))
        _, err = stop_viewer(self.proc)
        self.assertIn(self.proc.returncode, (0, -signal.SIGTERM))
        self.assertNotIn("SECRET_PATH_991", err)
        self.assertNotIn("SECRET_QUERY_992", err)
        self.assertNotIn("/v1/snapshot", err)
        self.assertIn("GET ", err)


if __name__ == "__main__":
    unittest.main()
