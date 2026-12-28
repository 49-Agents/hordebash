"""MCP Streamable HTTP server for the Hordebash fleet."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import weakref
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from mcp.server.connection import Connection
from mcp.server.lowlevel.server import NotificationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.session import ServerSession
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
)
from mcp.types import Tool as MCPTool

from . import contracts, identity, mail, models, sessions, tool_handlers
from .errors import (
    CLOSED,
    FORBIDDEN,
    INVALID_ARGUMENT,
    START_DISABLED,
    FleetError,
)
from .store import acquire_writer_lock, open_fleet_store
from ..paths import STATE_DIR

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = STATE_DIR + "/fleet/fleet.sqlite3"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 2151
LOOPBACK_HOSTS = ("127.0.0.1", "::1")
MCP_PATH = "/mcp"
ALLOWED_METHODS = frozenset({"POST", "GET", "DELETE"})

NOT_BOUND_CODE = "not_bound"
NOT_BOUND_MESSAGE = "this session has no fleet registration"

_ROLE_TO_LETTER: dict[str, str] = {
    "manager": "M",
    "planner": "P",
    "worker": "W",
}


def _allowed_hosts(port: int) -> list[str]:
    return [f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"]


def _allowed_origins(port: int) -> list[str]:
    return [
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
        f"http://[::1]:{port}",
    ]


def not_bound_payload() -> str:
    return json.dumps({"code": NOT_BOUND_CODE, "message": NOT_BOUND_MESSAGE})


def not_bound_result() -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=not_bound_payload())],
        is_error=True,
    )


def _fleet_error_result(exc: FleetError) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(exc.to_dict()))],
        is_error=True,
    )


def _error_result(code: str, message: str, *, details: dict[str, Any] | None = None) -> CallToolResult:
    return _fleet_error_result(FleetError(code, message, details=details))


def _ok_result(payload: Any) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload))],
        is_error=False,
    )


def _require_str_arg(args: dict[str, Any], key: str, *, max_length: int | None = None) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise FleetError(INVALID_ARGUMENT, f"{key} must be a non-empty string")
    if max_length is not None and len(val) > max_length:
        raise FleetError(INVALID_ARGUMENT, f"{key} exceeds maximum length of {max_length}")
    return val


async def _send_text(
    send: Callable[[dict[str, Any]], Awaitable[None]],
    status: int,
    text: str,
    headers: Iterable[tuple[bytes, bytes]] = (),
) -> None:
    body = text.encode("utf-8")
    raw_headers = [
        (b"content-type", b"text/plain; charset=utf-8"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store"),
        *headers,
    ]
    await send({"type": "http.response.start", "status": status, "headers": raw_headers})
    await send({"type": "http.response.body", "body": body})


class _RequestGuard:
    """ASGI guard enforcing loopback Host/Origin and the fixed endpoint surface."""

    def __init__(self, app: Callable[..., Awaitable[None]], *, port: int) -> None:
        self.app = app
        self.allowed_hosts = frozenset(host.lower() for host in _allowed_hosts(port))
        self.allowed_origins = frozenset(origin.lower() for origin in _allowed_origins(port))

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        kind = scope.get("type")
        if kind == "lifespan":
            await self.app(scope, receive, send)
            return
        if kind == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if kind != "http":
            return

        raw_headers = scope.get("headers") or []
        hosts = [value.decode("latin-1") for name, value in raw_headers if name == b"host"]
        if len(hosts) != 1 or hosts[0].lower() not in self.allowed_hosts:
            await _send_text(send, 421, "Misdirected Request\n")
            return

        origins = [value.decode("latin-1") for name, value in raw_headers if name == b"origin"]
        if len(origins) > 1 or (origins and origins[0].lower() not in self.allowed_origins):
            await _send_text(send, 403, "Forbidden\n")
            return

        method = scope.get("method", "")
        path = scope.get("path", "")
        if path == MCP_PATH:
            if method not in ALLOWED_METHODS:
                await _send_text(
                    send,
                    405,
                    "Method Not Allowed\n",
                    headers=[(b"allow", b"GET, POST, DELETE")],
                )
                return
        else:
            await _send_text(send, 404, "Not Found\n")
            return

        await self.app(scope, receive, send)


class FleetMCPServer(MCPServer):
    """The fleet MCP server with binding authentication and contract dispatch."""

    def __init__(self, *, port: int, conn: sqlite3.Connection | None = None, launch_on_start: bool = False) -> None:
        super().__init__("hordebash-fleet", version="0.1.0", log_level=None)
        self._launch_on_start = launch_on_start
        self._fleet_port = port
        self._conn = conn
        self._db_lock = threading.Lock()
        self._active_sessions: dict[str, weakref.WeakSet[Any]] = {}

        # Advertise tools/list_changed capability and override tools/list + tools/call
        # on the low-level server so each call inspects the live HTTP Authorization header
        # and current SQLite session state.
        orig_create_init = self._lowlevel_server.create_initialization_options

        def _create_init_options(
            notification_options: NotificationOptions | None = None,
            experimental_capabilities: dict[str, dict[str, Any]] | None = None,
            extensions: dict[str, dict[str, Any]] | None = None,
        ) -> Any:
            return orig_create_init(
                notification_options or NotificationOptions(tools_changed=True),
                experimental_capabilities,
                extensions,
            )

        self._lowlevel_server.create_initialization_options = _create_init_options  # type: ignore[method-assign]
        self._lowlevel_server.get_tool_input_schema = self._fleet_tool_input_schema
        self._lowlevel_server.add_request_handler(
            "tools/list", PaginatedRequestParams, self._fleet_list_tools
        )
        self._lowlevel_server.add_request_handler(
            "tools/call", CallToolRequestParams, self._fleet_call_tool
        )

    def _fleet_tool_input_schema(self, name: str) -> dict[str, Any] | None:
        try:
            return contracts.contract(name).input_schema
        except KeyError:
            return None

    async def list_tools(self) -> list[MCPTool]:
        return [
            MCPTool(
                name=tc.name,
                description=tc.summary,
                input_schema=tc.input_schema,
            )
            for tc in contracts.TOOLS
        ]

    @staticmethod
    def _extract_bearer_token(ctx: Any) -> str | None:
        request = getattr(ctx, "request", None)
        if request is None:
            return None
        auth_header = request.headers.get("authorization")
        if not auth_header:
            return None
        parts = auth_header.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return ""
        return parts[1].strip()

    def _resolve_caller(
        self, ctx: Any
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, FleetError | None]:
        token = self._extract_bearer_token(ctx)
        if token is None or self._conn is None:
            return None, None, None
        if not token:
            return None, None, None
        with self._db_lock:
            try:
                resolved = identity.resolve(self._conn, token)
            except FleetError as exc:
                return None, None, exc
        if resolved is None:
            return None, None, None
        session = resolved["session"]
        binding = resolved["binding"]
        mcp_session = getattr(ctx, "session", None)
        if isinstance(mcp_session, ServerSession):
            conn_obj = getattr(mcp_session, "_connection", None)
            target = conn_obj if isinstance(conn_obj, Connection) else mcp_session
            self._active_sessions.setdefault(session["id"], weakref.WeakSet()).add(target)
        return session, binding, None

    async def _notify_tools_changed(self, session_id: str) -> None:
        targets = list(self._active_sessions.get(session_id, ()))
        for target in targets:
            try:
                await target.send_tool_list_changed()
            except Exception:
                pass

    async def _fleet_list_tools(
        self, ctx: Any, params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        session, _binding, _auth_err = self._resolve_caller(ctx)
        if session is None:
            allowed = set(contracts.discoverable(None, bound=False, can_start=False))
        else:
            role_letter = _ROLE_TO_LETTER[session["role"]]
            allowed = set(
                contracts.discoverable(
                    role_letter,
                    bound=True,
                    can_start=bool(session["can_start"]),
                )
            )
        tools = [
            MCPTool(
                name=tc.name,
                description=tc.summary,
                input_schema=tc.input_schema,
            )
            for tc in contracts.TOOLS
            if tc.name in allowed
        ]
        return ListToolsResult(tools=tools)

    async def _fleet_call_tool(
        self, ctx: Any, params: CallToolRequestParams
    ) -> CallToolResult:
        session, binding, auth_err = self._resolve_caller(ctx)
        if auth_err is not None:
            return _fleet_error_result(auth_err)

        tool_name = params.name
        try:
            tc = contracts.contract(tool_name)
        except KeyError:
            if session is None:
                return _error_result(FORBIDDEN, "forbidden")
            return _error_result(INVALID_ARGUMENT, f"unknown tool: {tool_name!r}")

        if session is None:
            if tool_name == "hordebash_whoami":
                return not_bound_result()
            return _error_result(FORBIDDEN, "forbidden")

        role_letter = _ROLE_TO_LETTER[session["role"]]
        can_start = bool(session["can_start"])
        allowed = contracts.discoverable(role_letter, bound=True, can_start=can_start)
        if tool_name not in allowed:
            if "starter" in tc.callers and role_letter != "M" and not can_start:
                return _error_result(START_DISABLED, "start switch is disabled for this session")
            return _error_result(FORBIDDEN, "forbidden")

        assert binding is not None
        assert self._conn is not None
        args = dict(params.arguments or {})
        caller_id = session["id"]

        try:
            if tool_name == "hordebash_whoami":
                with self._db_lock:
                    info = sessions.whoami(self._conn, caller_id)
                caps = contracts.discoverable(
                    _ROLE_TO_LETTER[info["role"]], True, info["can_start"]
                )
                return _ok_result(
                    {
                        **info,
                        "binding": {
                            "id": binding["id"],
                            "generation": binding["generation"],
                            "client": binding["client"],
                        },
                        "parent": info["parent_display_id"],
                        "switch": info["can_start"],
                        "capabilities": caps,
                        "wake_mode": "mcp",
                    }
                )

            if tool_name == "hordebash_status":
                run_id = _require_str_arg(args, "run")
                with self._db_lock:
                    result = sessions.status(self._conn, caller_id, run_id)
                return _ok_result(result)

            if tool_name == "hordebash_catalog":
                backend = args.get("backend")
                if backend is not None and not isinstance(backend, str):
                    raise FleetError(INVALID_ARGUMENT, "backend must be a string")
                entries = models.catalog_view()
                if backend is not None:
                    entries = [entry for entry in entries if entry["backend"] == backend]
                defaults = {
                    role: {"backend": b, "model": m, "effort": e}
                    for role, (b, m, e) in models.ROLE_DEFAULTS.items()
                }
                return _ok_result({"exact_choices": entries, "default_by_role": defaults})

            if tool_name in ("hordebash_start_planner", "hordebash_start_worker"):
                role = "planner" if tool_name == "hordebash_start_planner" else "worker"
                request_id = _require_str_arg(args, "request_id", max_length=128)
                run_id = _require_str_arg(args, "run")
                name = _require_str_arg(args, "name")
                if role == "planner":
                    brief = _require_str_arg(args, "charter")
                    _require_str_arg(args, "base_ref")
                else:
                    brief = _require_str_arg(args, "brief")
                    if args.get("assignment") is not None:
                        raise FleetError(CLOSED, "assignment at start is not available yet")
                model = args.get("model")
                effort = args.get("effort")
                can_start_arg = args.get("can_start", False)
                decision_ref = args.get("decision_ref")
                with self._db_lock:
                    result = sessions.start_session(
                        self._conn,
                        caller_id=caller_id,
                        request_id=request_id,
                        run_id=run_id,
                        role=role,
                        name=name,
                        brief=brief,
                        model=model,
                        effort=effort,
                        can_start=can_start_arg,
                        decision_ref=decision_ref,
                    )
                    mail.ensure_link(
                        self._conn,
                        result["session"]["run_id"],
                        caller_id,
                        result["session"]["id"],
                        "parent",
                    )
                if self._launch_on_start and not result.get("owner_question") and result.get("session", {}).get("state") not in ("cancelled", "completed"):
                    from . import supervisor

                    supervisor.launch_in_background(
                        supervisor.db_path_of(self._conn), result["session"]["id"], brief, args.get("workspace")
                    )
                return _ok_result(result)

            if tool_name == "hordebash_set_start":
                request_id = _require_str_arg(args, "request_id", max_length=128)
                target_session = _require_str_arg(args, "session")
                if "can_start" not in args:
                    raise FleetError(INVALID_ARGUMENT, "can_start is required")
                if "revision" not in args:
                    raise FleetError(INVALID_ARGUMENT, "revision is required")
                if args.get("run") is not None and args.get("run") != session["run_id"]:
                    raise FleetError(FORBIDDEN, "forbidden")
                with self._db_lock:
                    result = sessions.set_start(
                        self._conn,
                        caller_id=caller_id,
                        request_id=request_id,
                        session_id=target_session,
                        can_start=args["can_start"],
                        revision=args["revision"],
                    )
                await self._notify_tools_changed(target_session)
                return _ok_result(result)

            if tool_name == "hordebash_receipt":
                original_request_id = _require_str_arg(
                    args, "original_request_id", max_length=128
                )
                if args.get("run") is not None and args.get("run") != session["run_id"]:
                    raise FleetError(FORBIDDEN, "forbidden")
                with self._db_lock:
                    row = self._conn.execute(
                        "SELECT id, operation, input_digest, result_json, created_at "
                        "FROM receipts WHERE session_id = ? AND request_id = ?",
                        (caller_id, original_request_id),
                    ).fetchone()
                if row is None:
                    return _ok_result(
                        {
                            "status": "absent",
                            "scoped_result_reference": None,
                            "original_request_id": original_request_id,
                        }
                    )
                r_id, op, digest, result_json, created_at = row
                return _ok_result(
                    {
                        "status": "completed",
                        "scoped_result_reference": {
                            "receipt_id": r_id,
                            "operation": op,
                            "input_digest": digest,
                            "created_at": created_at,
                            "result": json.loads(result_json),
                        },
                        "original_request_id": original_request_id,
                    }
                )

            handled = await tool_handlers.dispatch_tool(
                self._conn,
                self._db_lock,
                tool_name=tool_name,
                session=session,
                args=args,
            )
            if handled is not None:
                return _ok_result(handled)

            return _error_result(CLOSED, "not available yet")
        except FleetError as exc:
            return _fleet_error_result(exc)
        except Exception:
            logger.exception("Unhandled error executing tool %r", tool_name)
            return _error_result(CLOSED, "internal server error")

    def streamable_http_app(self, **kwargs: Any) -> Any:
        app = super().streamable_http_app(**kwargs)
        app.router.redirect_slashes = False
        return _RequestGuard(app, port=self._fleet_port)


def transport_security(port: int) -> TransportSecuritySettings:
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_allowed_hosts(port),
        allowed_origins=_allowed_origins(port),
        validate_host=True,
        validate_origin=True,
    )


def create_server(
    port: int = DEFAULT_PORT,
    *,
    conn: sqlite3.Connection | None = None,
    launch_on_start: bool = False,
) -> FleetMCPServer:
    """Build the fleet MCP server with all 29 contracts and binding auth."""
    return FleetMCPServer(port=port, conn=conn, launch_on_start=launch_on_start)


async def _serve_async(server: FleetMCPServer, host: str, port: int) -> None:
    await server.run_streamable_http_async(
        host=host,
        port=port,
        streamable_http_path=MCP_PATH,
        transport_security=transport_security(port),
    )


def serve(
    db_path: str = DEFAULT_DB_PATH,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    supervise: bool = True,
) -> None:
    """Open the fleet store, take the writer lock, and serve MCP at /mcp; launch and supervise sessions."""
    if host not in LOOPBACK_HOSTS:
        raise ValueError("host must be a loopback address (127.0.0.1 or ::1)")
    conn = open_fleet_store(db_path)
    try:
        lock = acquire_writer_lock(db_path)
        try:
            server = create_server(port, conn=conn, launch_on_start=supervise)
            watcher = None
            if supervise:
                from .supervisor import Supervisor, db_path_of

                watcher = Supervisor(db_path_of(conn))
                watcher.start()
            try:
                asyncio.run(_serve_async(server, host, port))
            finally:
                if watcher is not None:
                    watcher.stop()
        finally:
            lock.close()
    finally:
        conn.close()
