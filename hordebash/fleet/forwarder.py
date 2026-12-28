"""Stdio-to-Streamable-HTTP MCP forwarder for bound fleet sessions."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import os
import urllib.parse
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp.client.streamable_http import streamable_http_client
from mcp.server.stdio import stdio_server
from mcp.shared._error_metadata import ErrorMetadata
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.shared.exceptions import ConnectionClosedError, SessionNotFoundError
from mcp.shared.message import SessionMessage
from mcp.types import (
    CONNECTION_CLOSED,
    INVALID_REQUEST,
    ErrorData,
    JSONRPCError,
    JSONRPCNotification,
    JSONRPCRequest,
    JSONRPCResponse,
    RequestId,
)

# copied from server.py so the forwarder does not import the whole server stack at start
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 2151
MCP_PATH = "/mcp"

logger = logging.getLogger(__name__)

DEFAULT_MCP_URL = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}{MCP_PATH}"
_REINIT_RETRY_DELAYS: tuple[float, ...] = (0.05, 0.1, 0.2, 0.4, 0.8)


def validate_loopback_url(url: str) -> str:
    """Validate that *url* is an HTTP loopback URL without embedded credentials."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("forwarder URL must be a non-empty string")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "http":
        raise ValueError("forwarder URL must use http:// on a loopback host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("forwarder URL must not contain userinfo")
    host = parsed.hostname
    if not host:
        raise ValueError("forwarder URL must include a loopback hostname")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("forwarder URL has an invalid port") from exc
    if host.lower() != "localhost":
        try:
            addr = ipaddress.ip_address(host)
        except ValueError as exc:
            raise ValueError(
                "forwarder URL host must be loopback (127.0.0.1, ::1, or localhost)"
            ) from exc
        if not addr.is_loopback:
            raise ValueError(
                "forwarder URL host must be loopback (127.0.0.1, ::1, or localhost)"
            )
    return url


def read_secret_file(path: str | os.PathLike[str]) -> str:
    """Read a binding secret from *path* without exposing it in errors."""
    secret_path = Path(os.path.expanduser(os.fspath(path)))
    try:
        raw = secret_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"cannot read secret file {secret_path}: {exc}") from exc
    secret = raw.strip()
    if not secret:
        raise RuntimeError(f"secret file {secret_path} is empty")
    return secret


@dataclass
class _PendingRequest:
    request: JSONRPCRequest
    conn_gen: int
    retried: bool = False


def _is_stream_closed_error(exc: BaseException) -> bool:
    return type(exc).__name__ in ("ClosedResourceError", "BrokenResourceError", "EndOfStream")


def _is_reconnectable_error(session_msg: SessionMessage) -> bool:
    """Return True if *session_msg* indicates session expiry or connection loss."""
    msg = session_msg.message
    if not isinstance(msg, JSONRPCError):
        return False
    meta = session_msg.metadata
    if isinstance(meta, ErrorMetadata) and meta.error_type in (
        SessionNotFoundError,
        ConnectionClosedError,
    ):
        return True
    if msg.error.code == CONNECTION_CLOSED:
        return True
    if msg.error.code == INVALID_REQUEST and "session" in msg.error.message.lower():
        return True
    return False


class _ForwarderBridge:
    """Manages stdio-to-Streamable-HTTP forwarding with transparent re-initialization."""

    def __init__(self, *, binding_id: str, url: str, secret: str) -> None:
        self._binding_id = binding_id
        self._url = url
        self._secret = secret

        self._saved_init: JSONRPCRequest | None = None
        self._saved_initialized: bool = False

        self._pending: dict[RequestId, _PendingRequest] = {}
        self._retry_queue: list[_PendingRequest] = []

        self._conn_gen: int = 0
        self._http_write: Any = None
        self._ready_event: asyncio.Event = asyncio.Event()
        self._reconnect_event: asyncio.Event = asyncio.Event()
        self._shutdown_event: asyncio.Event = asyncio.Event()

        self._reinit_id: RequestId | None = None
        self._reinit_reply: SessionMessage | None = None
        self._reinit_event: asyncio.Event | None = None

    def _request_reconnect(self) -> None:
        if not self._reconnect_event.is_set():
            self._ready_event = asyncio.Event()
            self._reconnect_event.set()

    async def _send_stdio_error(
        self,
        stdio_write: Any,
        request_id: RequestId,
        code: int,
        message: str,
    ) -> None:
        err = JSONRPCError(
            jsonrpc="2.0",
            id=request_id,
            error=ErrorData(code=code, message=message),
        )
        try:
            await stdio_write.send(SessionMessage(err))
        except Exception as exc:
            if not _is_stream_closed_error(exc):
                raise

    async def _read_upstream(
        self,
        http_read: Any,
        stdio_write: Any,
    ) -> None:
        try:
            async for item in http_read:
                if isinstance(item, Exception):
                    logger.debug("Upstream transport error for binding %s", self._binding_id)
                    continue
                msg = item.message
                if (
                    self._reinit_id is not None
                    and isinstance(msg, (JSONRPCResponse, JSONRPCError))
                    and msg.id == self._reinit_id
                ):
                    self._reinit_reply = item
                    if self._reinit_event is not None:
                        self._reinit_event.set()
                    continue

                if isinstance(msg, (JSONRPCResponse, JSONRPCError)) and msg.id in self._pending:
                    pending = self._pending[msg.id]
                    if (
                        _is_reconnectable_error(item)
                        and not pending.retried
                        and pending.request.method != "initialize"
                        and self._saved_init is not None
                    ):
                        self._pending.pop(msg.id, None)
                        pending.retried = True
                        self._retry_queue.append(pending)
                        self._request_reconnect()
                        continue
                    self._pending.pop(msg.id, None)
                    await stdio_write.send(SessionMessage(msg))
                    continue

                await stdio_write.send(SessionMessage(msg))
        except Exception as exc:
            if not _is_stream_closed_error(exc):
                raise
        finally:
            if not self._shutdown_event.is_set() and not self._reconnect_event.is_set():
                if self._pending or self._reinit_event is not None:
                    self._request_reconnect()

    async def _perform_reinit(self, http_write: Any, conn_gen: int) -> bool:
        """Replay initialize + notifications/initialized on a fresh upstream session."""
        assert self._saved_init is not None
        for attempt in range(len(_REINIT_RETRY_DELAYS) + 1):
            if self._shutdown_event.is_set():
                return False
            reinit_id: RequestId = f"__hordebash_reinit_{conn_gen}_{attempt}"
            self._reinit_id = reinit_id
            self._reinit_reply = None
            self._reinit_event = asyncio.Event()
            reinit_req = self._saved_init.model_copy(update={"id": reinit_id})
            try:
                await http_write.send(SessionMessage(reinit_req))
            except Exception as exc:
                self._reinit_id = None
                self._reinit_event = None
                if _is_stream_closed_error(exc):
                    return False
                raise

            await self._reinit_event.wait()
            reply = self._reinit_reply
            self._reinit_id = None
            self._reinit_event = None

            if reply is not None and isinstance(reply.message, JSONRPCResponse):
                if self._saved_initialized:
                    await http_write.send(
                        SessionMessage(
                            JSONRPCNotification(
                                jsonrpc="2.0",
                                method="notifications/initialized",
                            )
                        )
                    )
                return True

            if (
                reply is not None
                and _is_reconnectable_error(reply)
                and attempt < len(_REINIT_RETRY_DELAYS)
            ):
                await asyncio.sleep(_REINIT_RETRY_DELAYS[attempt])
                continue
            return False
        return False

    async def _upstream_supervisor(self, stdio_write: Any) -> None:
        headers = {"Authorization": f"Bearer {self._secret}"}
        need_reinit = False

        while not self._shutdown_event.is_set():
            self._reconnect_event = asyncio.Event()
            self._conn_gen += 1
            conn_gen = self._conn_gen
            self._http_write = None

            async with AsyncExitStack() as stack:
                http_client = await stack.enter_async_context(
                    create_mcp_http_client(headers=headers)
                )
                http_read, http_write = await stack.enter_async_context(
                    streamable_http_client(
                        self._url,
                        http_client=http_client,
                        terminate_on_close=True,
                        keep_open_on_network_error=True,
                    )
                )
                self._http_write = http_write

                read_task = asyncio.create_task(
                    self._read_upstream(http_read, stdio_write)
                )
                try:
                    if need_reinit and self._saved_init is not None:
                        ok = await self._perform_reinit(http_write, conn_gen)
                        if not ok:
                            while self._retry_queue:
                                failed = self._retry_queue.pop(0)
                                await self._send_stdio_error(
                                    stdio_write,
                                    failed.request.id,
                                    CONNECTION_CLOSED,
                                    "upstream reconnect failed",
                                )
                            self._ready_event.set()
                            break

                    self._ready_event.set()

                    while self._retry_queue:
                        pending = self._retry_queue.pop(0)
                        pending.conn_gen = conn_gen
                        self._pending[pending.request.id] = pending
                        try:
                            await http_write.send(SessionMessage(pending.request))
                        except Exception as exc:
                            if not _is_stream_closed_error(exc):
                                raise
                            self._pending.pop(pending.request.id, None)
                            await self._send_stdio_error(
                                stdio_write,
                                pending.request.id,
                                CONNECTION_CLOSED,
                                "upstream connection closed",
                            )

                    await self._reconnect_event.wait()
                finally:
                    read_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await read_task

            self._http_write = None
            if self._shutdown_event.is_set():
                break

            for req_id, pending in list(self._pending.items()):
                self._pending.pop(req_id, None)
                if not pending.retried and pending.request.method != "initialize":
                    pending.retried = True
                    self._retry_queue.append(pending)
                else:
                    await self._send_stdio_error(
                        stdio_write,
                        req_id,
                        CONNECTION_CLOSED,
                        "upstream connection closed",
                    )

            need_reinit = self._saved_init is not None

    async def _read_stdio(self, stdio_read: Any, stdio_write: Any) -> None:
        try:
            async for item in stdio_read:
                if isinstance(item, Exception):
                    continue
                msg = item.message
                if isinstance(msg, JSONRPCRequest):
                    if msg.method == "initialize":
                        self._saved_init = msg
                    pending = _PendingRequest(request=msg, conn_gen=self._conn_gen)
                    while True:
                        await self._ready_event.wait()
                        http_write = self._http_write
                        if http_write is None:
                            if self._shutdown_event.is_set():
                                break
                            continue
                        pending.conn_gen = self._conn_gen
                        self._pending[msg.id] = pending
                        try:
                            await http_write.send(SessionMessage(msg))
                            break
                        except Exception as exc:
                            if not _is_stream_closed_error(exc):
                                raise
                            self._pending.pop(msg.id, None)
                            if (
                                not pending.retried
                                and msg.method != "initialize"
                                and self._saved_init is not None
                            ):
                                pending.retried = True
                                self._retry_queue.append(pending)
                                self._request_reconnect()
                                break
                            await self._send_stdio_error(
                                stdio_write,
                                msg.id,
                                CONNECTION_CLOSED,
                                "upstream connection closed",
                            )
                            break
                else:
                    if (
                        isinstance(msg, JSONRPCNotification)
                        and msg.method == "notifications/initialized"
                    ):
                        self._saved_initialized = True
                    await self._ready_event.wait()
                    http_write = self._http_write
                    if http_write is not None:
                        try:
                            await http_write.send(SessionMessage(msg))
                        except Exception as exc:
                            if not _is_stream_closed_error(exc):
                                raise
        finally:
            self._shutdown_event.set()
            self._reconnect_event.set()

    async def run(self) -> None:
        async with stdio_server() as (stdio_read, stdio_write):
            async with asyncio.TaskGroup() as tg:
                tg.create_task(self._upstream_supervisor(stdio_write))
                await self._read_stdio(stdio_read, stdio_write)


async def run_forwarder_async(
    *,
    binding_id: str,
    secret_file: str | os.PathLike[str],
    url: str = DEFAULT_MCP_URL,
) -> None:
    """Run the stdio MCP forwarder until stdin closes."""
    validate_loopback_url(url)
    secret = read_secret_file(secret_file)
    logger.debug("Starting stdio forwarder for binding %s", binding_id)
    bridge = _ForwarderBridge(binding_id=binding_id, url=url, secret=secret)
    await bridge.run()


def forward(
    *,
    binding_id: str,
    secret_file: str | os.PathLike[str],
    url: str = DEFAULT_MCP_URL,
) -> None:
    """Synchronous entry point for the stdio MCP forwarder."""
    validate_loopback_url(url)
    _ = read_secret_file(secret_file)
    asyncio.run(
        run_forwarder_async(
            binding_id=binding_id,
            secret_file=secret_file,
            url=url,
        )
    )
