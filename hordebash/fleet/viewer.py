"""Read-only HTTP viewer for Hordebash fleet snapshots."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import signal
import socket
import sys
import threading
from typing import Any

DEFAULT_VIEW_HOST = "127.0.0.1"
DEFAULT_VIEW_PORT = 2150
LOOPBACK_HOSTS = ("127.0.0.1", "::1")

WEB_DIR = Path(__file__).resolve().parent / "web"

_ALLOWED_LOG_METHODS = frozenset(
    {"GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE", "CONNECT"}
)

_ASSET_SPECS: tuple[tuple[str, str, str], ...] = (
    ("/assets/style.css", "style.css", "text/css; charset=utf-8"),
    ("/assets/app.js", "app.js", "application/javascript; charset=utf-8"),
    ("/assets/map.js", "map.js", "application/javascript; charset=utf-8"),
    ("/assets/dots.js", "dots.js", "application/javascript; charset=utf-8"),
    ("/assets/icons.js", "icons.js", "application/javascript; charset=utf-8"),
    ("/assets/map.css", "map.css", "text/css; charset=utf-8"),
    ("/assets/Zen-Light.woff2", "Zen-Light.woff2", "font/woff2"),
    ("/assets/Zen-Regular.woff2", "Zen-Regular.woff2", "font/woff2"),
    ("/assets/OFL-ZenKakuGothicNew.txt", "OFL-ZenKakuGothicNew.txt", "text/plain; charset=utf-8"),
)

SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    (
        "Content-Security-Policy",
        "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    ),
    ("Cross-Origin-Resource-Policy", "same-origin"),
)

_BODY_BAD_REQUEST = b'{"error":"bad_request"}\n'
_BODY_NOT_FOUND = b'{"error":"not_found"}\n'
_BODY_METHOD_NOT_ALLOWED = b'{"error":"method_not_allowed"}\n'
_BODY_SNAPSHOT_UNAVAILABLE = b'{"error":"snapshot_unavailable"}\n'


def build_asset_map(web_dir: Path = WEB_DIR) -> tuple[Path, dict[str, tuple[Path, str]]]:
    """Validate and freeze the fixed web shell and asset allow-list at startup."""
    resolved_root = web_dir.resolve()
    index_path = (resolved_root / "index.html").resolve()
    if not index_path.is_file() or index_path.parent != resolved_root:
        raise RuntimeError(f"missing viewer shell: {index_path}")

    assets: dict[str, tuple[Path, str]] = {}
    for route, filename, content_type in _ASSET_SPECS:
        asset_path = (resolved_root / filename).resolve()
        if not asset_path.is_file() or asset_path.parent != resolved_root:
            raise RuntimeError(f"missing viewer asset: {asset_path}")
        assets[route] = (asset_path, content_type)
    return index_path, assets


class _ViewerHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        *,
        snapshot_dir: Path,
        index_path: Path,
        assets: dict[str, tuple[Path, str]],
    ) -> None:
        self.snapshot_dir = snapshot_dir
        self.index_path = index_path
        self.assets = assets
        super().__init__(server_address, handler_class)


class _IPv6ViewerHTTPServer(_ViewerHTTPServer):
    address_family = socket.AF_INET6


class ViewerRequestHandler(BaseHTTPRequestHandler):
    """Strict read-only handler serving /, fixed assets, and /v1/snapshot."""

    protocol_version = "HTTP/1.1"
    server: _ViewerHTTPServer

    def version_string(self) -> str:
        return "hordebash-viewer"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def log_error(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        command = getattr(self, "command", None)
        method = command if command in _ALLOWED_LOG_METHODS else "INVALID"
        sys.stderr.write(f"{method} {code}\n")

    def send_error(
        self,
        code: int,
        message: str | None = None,
        explain: str | None = None,
    ) -> None:
        self.close_connection = True
        if code in (405, 501):
            self._send_bytes(
                405,
                "application/json",
                _BODY_METHOD_NOT_ALLOWED,
                send_body=getattr(self, "command", "") != "HEAD",
                extra_headers=(("Allow", "GET, HEAD"),),
            )
            return
        self._send_bytes(
            400,
            "application/json",
            _BODY_BAD_REQUEST,
            send_body=getattr(self, "command", "") != "HEAD",
        )

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
        *,
        send_body: bool,
        extra_headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in SECURITY_HEADERS:
            self.send_header(name, value)
        for name, value in extra_headers:
            self.send_header(name, value)
        self.end_headers()
        if send_body and body:
            self.wfile.write(body)

    def _has_forbidden_headers_or_body(self) -> bool:
        for name in self.headers.keys():
            lowered = name.lower()
            if lowered in (
                "upgrade",
                "x-http-method-override",
                "x-method-override",
                "x-http-method",
                "transfer-encoding",
            ):
                return True
        for raw_len in self.headers.get_all("Content-Length") or ():
            text = raw_len.strip()
            if not text.isdigit():
                return True
            if int(text) > 0:
                return True
        return False

    def _is_rejected_target(self, target: str) -> bool:
        if not target.startswith("/"):
            return True
        if "?" in target or "#" in target or "\\" in target or "%" in target:
            return True
        if ".." in target or "//" in target:
            return True
        return False

    def _handle(self, send_body: bool) -> None:
        if self.command not in ("GET", "HEAD"):
            self.close_connection = True
            self._send_bytes(
                405,
                "application/json",
                _BODY_METHOD_NOT_ALLOWED,
                send_body=self.command != "HEAD",
                extra_headers=(("Allow", "GET, HEAD"),),
            )
            return

        if self._has_forbidden_headers_or_body():
            self.close_connection = True
            self._send_bytes(
                400,
                "application/json",
                _BODY_BAD_REQUEST,
                send_body=send_body,
            )
            return

        target = self.path
        if self._is_rejected_target(target):
            self._send_bytes(
                400,
                "application/json",
                _BODY_BAD_REQUEST,
                send_body=send_body,
            )
            return

        if target == "/":
            body = self.server.index_path.read_bytes()
            self._send_bytes(200, "text/html; charset=utf-8", body, send_body=send_body)
            return

        if target == "/v1/snapshot":
            snapshot_file = self.server.snapshot_dir / "snapshot.json"
            try:
                if not snapshot_file.is_file():
                    raise FileNotFoundError(snapshot_file)
                body = snapshot_file.read_bytes()
            except OSError:
                self._send_bytes(
                    503,
                    "application/json",
                    _BODY_SNAPSHOT_UNAVAILABLE,
                    send_body=send_body,
                )
                return
            self._send_bytes(200, "application/json", body, send_body=send_body)
            return

        asset = self.server.assets.get(target)
        if asset is not None:
            asset_path, content_type = asset
            body = asset_path.read_bytes()
            self._send_bytes(200, content_type, body, send_body=send_body)
            return

        self._send_bytes(
            404,
            "application/json",
            _BODY_NOT_FOUND,
            send_body=send_body,
        )

    def do_GET(self) -> None:
        self._handle(send_body=True)

    def do_HEAD(self) -> None:
        self._handle(send_body=False)

    def do_POST(self) -> None:
        self._handle(send_body=False)

    def do_PUT(self) -> None:
        self._handle(send_body=False)

    def do_PATCH(self) -> None:
        self._handle(send_body=False)

    def do_DELETE(self) -> None:
        self._handle(send_body=False)

    def do_OPTIONS(self) -> None:
        self._handle(send_body=False)

    def do_TRACE(self) -> None:
        self._handle(send_body=False)

    def do_CONNECT(self) -> None:
        self._handle(send_body=False)


def create_viewer_server(
    snapshot_dir: str | Path,
    host: str = DEFAULT_VIEW_HOST,
    port: int = DEFAULT_VIEW_PORT,
    *,
    web_dir: Path = WEB_DIR,
) -> _ViewerHTTPServer:
    """Create the configured read-only viewer HTTP server without starting the loop."""
    if host not in LOOPBACK_HOSTS:
        raise ValueError("host must be a loopback address (127.0.0.1 or ::1)")
    resolved_snapshot_dir = Path(snapshot_dir).expanduser().resolve()
    index_path, assets = build_asset_map(web_dir)
    server_cls = _IPv6ViewerHTTPServer if ":" in host else _ViewerHTTPServer
    return server_cls(
        (host, port),
        ViewerRequestHandler,
        snapshot_dir=resolved_snapshot_dir,
        index_path=index_path,
        assets=assets,
    )


def view(
    snapshot_dir: str | Path,
    host: str = DEFAULT_VIEW_HOST,
    port: int = DEFAULT_VIEW_PORT,
) -> None:
    """Serve the read-only fleet UI and snapshot endpoint on a loopback address."""
    server = create_viewer_server(snapshot_dir, host=host, port=port)

    previous_sigterm = None
    if threading.current_thread() is threading.main_thread():
        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            threading.Thread(target=server.shutdown, daemon=True).start()

        previous_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)

    try:
        server.serve_forever()
    finally:
        if previous_sigterm is not None:
            signal.signal(signal.SIGTERM, previous_sigterm)
        server.server_close()
