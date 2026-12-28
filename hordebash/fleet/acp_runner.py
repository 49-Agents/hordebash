"""ACP runner for DeepSeek and Gemini fleet sessions."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import queue
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import uuid

from . import accounts, availability, briefs, config, identity, mail, models, snapshot
from .config import Account, FleetSettings
from .errors import (
    CLOSED,
    CONTINUITY_ERROR,
    INVALID_ARGUMENT,
    INVALID_SETTINGS,
    NOT_BOUND,
    FleetError,
)
from .sessions import _new_id, _now, _record_event, _write_tx
from .store import open_fleet_store

TMUX_SOCKET = "hordebash-fleet"
ACP_BACKENDS = ("deepseek", "gemini")
NUDGE_PROMPT = "You have new Hordebash mail. Call hordebash_inbox_next."
DEFAULT_DEEPSEEK_LAUNCHER_CONFIG = os.path.expanduser("~/.config/hordebash/deepseek-launcher.json")

_STRIP_ENV_KEYS = (
    "ANTHROPIC_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDECODE",
    "CLAUDE_CODE_SESSION_ID",
    "CODEX_THREAD_ID",
    "CLAUDE_CONFIG_DIR",
    "HORDEBASH_MANAGER_PROVIDER",
)

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
_CLOSED_SESSION_STATES = frozenset({"cancelled", "completed", "stopped"})


class ACPTurnError(RuntimeError):
    """Structured error raised when an ACP request returns a JSON-RPC error or non-end_turn."""

    def __init__(self, message: str, payload: dict[str, Any] | str) -> None:
        super().__init__(message)
        self.payload = payload


def _ensure_private_dir(path: Path) -> None:
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for directory in reversed(missing):
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            continue
        os.chmod(directory, 0o700)
    if path.is_dir():
        os.chmod(path, 0o700)


def _write_private_bytes(path: Path, data: bytes) -> Path:
    _ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise
    return path


def _write_private_json(path: Path, payload: dict[str, Any]) -> Path:
    return _write_private_bytes(path, (json.dumps(payload, indent=2) + "\n").encode("utf-8"))


def _tmux_session_name(display_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", f"fleet-{display_id}").strip("-")
    if not cleaned:
        raise FleetError(INVALID_ARGUMENT, "session display_id cannot form a tmux name")
    return cleaned[:180]


def _resolve_workspace(workspace: str | os.PathLike[str]) -> str:
    if not isinstance(workspace, (str, os.PathLike)):
        raise FleetError(INVALID_ARGUMENT, "workspace must be a directory path")
    raw = os.fspath(workspace)
    if not raw.strip():
        raise FleetError(INVALID_ARGUMENT, "workspace must be a non-empty path")
    resolved = os.path.abspath(os.path.expanduser(raw))
    if not os.path.isdir(resolved):
        raise FleetError(INVALID_ARGUMENT, f"workspace does not exist: {resolved}")
    return resolved


def _load_session_context(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    if not isinstance(session_id, str) or not session_id.strip():
        raise FleetError(INVALID_ARGUMENT, "session_id must be a non-empty string")
    row = conn.execute(
        "SELECT s.id, s.display_id, s.run_id, s.parent_id, s.role, s.brief, s.can_start, "
        "s.backend, s.model, s.effort, s.model_source, s.state, s.binding_generation, "
        "r.display_id, r.phase, p.display_id "
        "FROM sessions s "
        "JOIN runs r ON r.id = s.run_id "
        "LEFT JOIN sessions p ON p.id = s.parent_id "
        "WHERE s.id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        raise FleetError(NOT_BOUND, f"session not found: {session_id!r}")
    (
        s_id,
        display_id,
        run_id,
        parent_id,
        role,
        brief,
        can_start,
        backend,
        model,
        effort,
        model_source,
        state,
        binding_generation,
        run_display,
        run_phase,
        parent_display,
    ) = row
    if run_phase != "open" or state in ("cancelled", "completed"):
        raise FleetError(CLOSED, "session or run is closed")
    if backend not in ACP_BACKENDS:
        raise FleetError(INVALID_ARGUMENT, f"backend {backend!r} is not an ACP backend")
    return {
        "session_id": str(s_id),
        "display_id": str(display_id),
        "run_id": str(run_id),
        "parent_id": parent_id,
        "role": str(role),
        "brief": str(brief),
        "can_start": bool(can_start),
        "backend": str(backend),
        "model": str(model),
        "effort": str(effort),
        "model_source": str(model_source),
        "state": str(state),
        "binding_generation": int(binding_generation),
        "run_display": str(run_display),
        "parent_display": str(parent_display) if parent_display is not None else None,
    }


def _resolve_account_details(
    conn: sqlite3.Connection,
    settings: FleetSettings,
    account_ref: str,
    backend: str,
) -> tuple[str | None, str | None]:
    matched: Account | None = None
    for entry in settings.accounts:
        if entry.ref == account_ref:
            matched = entry
            break

    row = conn.execute(
        "SELECT a.id, a.provider, ap.home_path, a.home_ref "
        "FROM accounts a "
        "LEFT JOIN account_profiles ap ON ap.account_id = a.id "
        "WHERE a.account_ref = ?",
        (account_ref,),
    ).fetchone()

    account_id = str(row[0]) if row is not None else None
    provider = matched.provider if matched is not None else (str(row[1]) if row is not None else None)
    if provider is not None and provider != backend:
        raise FleetError(
            INVALID_ARGUMENT,
            f"account {account_ref!r} belongs to {provider!r}, not {backend!r}",
        )
    home: str | None = None
    if matched is not None and matched.home:
        home = os.path.expanduser(matched.home)
    elif row is not None and row[2]:
        home = os.path.expanduser(str(row[2]))

    if backend == "gemini" and not home:
        raise FleetError(
            INVALID_SETTINGS,
            f"gemini account {account_ref!r} requires a home directory",
        )
    return account_id, home


def _forwarder_command(
    settings: FleetSettings,
    binding_id: str,
    secret_path: str | os.PathLike[str],
) -> list[str]:
    url = f"http://{settings.mcp_host}:{settings.mcp_port}/mcp"
    return [
        sys.executable,
        "-m",
        "hordebash.fleet",
        "forward",
        "--binding",
        binding_id,
        "--secret-file",
        os.fspath(secret_path),
        "--url",
        url,
    ]


def _sanitized_base_env(extra_pythonpath: bool = True) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("HORDEBASH_") and key not in _STRIP_ENV_KEYS
    }
    if extra_pythonpath:
        existing = env.get("PYTHONPATH", "")
        parts = [p for p in existing.split(os.pathsep) if p] if existing else []
        if _REPO_ROOT not in parts:
            parts.insert(0, _REPO_ROOT)
        env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def _build_acp_env(backend: str, account_home: str | None) -> dict[str, str]:
    env = _sanitized_base_env(extra_pythonpath=True)
    if backend == "deepseek":
        launcher_cfg = os.environ.get("DEEP_LAUNCHER_CONFIG")
        if account_home and os.path.isfile(account_home):
            launcher_cfg = account_home
        elif not launcher_cfg:
            launcher_cfg = DEFAULT_DEEPSEEK_LAUNCHER_CONFIG
        env["DEEP_LAUNCHER_CONFIG"] = launcher_cfg
        env["DSH_PERMISSION_MODE"] = "danger-full-access"
        env["DSH_TELEMETRY_DISABLED"] = "1"
    elif backend == "gemini":
        real_home = Path(os.environ.get("HOME") or Path.home())
        if "GIT_CONFIG_GLOBAL" not in env and (real_home / ".gitconfig").is_file():
            env["GIT_CONFIG_GLOBAL"] = str(real_home / ".gitconfig")
        if "GH_CONFIG_DIR" not in env and (real_home / ".config" / "gh").is_dir():
            env["GH_CONFIG_DIR"] = str(real_home / ".config" / "gh")
        if account_home:
            env["HOME"] = account_home
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    return env


def _render_first_prompt(ctx: dict[str, Any], prompt: str, *, is_resume: bool) -> str:
    body = prompt if isinstance(prompt, str) else ""
    if body.lstrip().startswith("Hordebash Fleet Brief ("):
        return body
    model_label = snapshot.label_for(ctx["model"])
    if model_label == "unknown":
        model_label = ctx["model"]
    rendered = briefs.render(
        ctx["role"],
        can_start=ctx["can_start"],
        run_display=ctx["run_display"],
        session_display=ctx["display_id"],
        parent_display=ctx["parent_display"],
        model_label=model_label,
        effort=ctx["effort"],
        event="resume" if is_resume else None,
    )
    if not body.strip():
        return rendered
    return f"{rendered}\n{body}"


class ACPClient:
    """Serialized JSON-RPC over stdio ACP client with safe logging and private stderr."""

    def __init__(
        self,
        command: str,
        workspace: str,
        env: dict[str, str],
        protocol_log: Any,
        stderr_file: Any,
        *,
        label: str,
    ) -> None:
        self.label = label
        self.protocol_log = protocol_log
        self.events: queue.Queue[Any] = queue.Queue()
        self.serial = 0
        self.child = subprocess.Popen(
            shlex.split(command),
            cwd=workspace,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            text=True,
            start_new_session=True,
            bufsize=1,
        )
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._reader.start()

    def _read_stdout(self) -> None:
        assert self.child.stdout is not None
        try:
            for line in self.child.stdout:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    event = json.loads(stripped)
                    if not isinstance(event, dict):
                        raise ValueError("non-object ACP frame")
                    self.events.put(event)
                except ValueError:
                    self.events.put(RuntimeError(f"Malformed {self.label} ACP output"))
        finally:
            self.events.put(RuntimeError(f"{self.label} ACP process closed its output"))

    def send(self, frame: dict[str, Any]) -> None:
        assert self.child.stdin is not None
        self.child.stdin.write(json.dumps(frame, ensure_ascii=False) + "\n")
        self.child.stdin.flush()

    def request(self, method: str, params: dict[str, Any], *, timeout: float = 60.0) -> dict[str, Any]:
        self.serial += 1
        request_id = self.serial
        self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        end = time.monotonic() + timeout
        while True:
            remaining = max(0.0, end - time.monotonic())
            try:
                event = self.events.get(timeout=remaining)
            except queue.Empty as exc:
                raise RuntimeError(
                    f"{self.label} ACP timed out during {method}; inspect native session before retrying"
                ) from exc
            if isinstance(event, Exception):
                raise event
            if event.get("method") == "session/request_permission":
                options = event.get("params", {}).get("options", [])
                option = next((o for o in options if o.get("kind") == "allow_once"), None)
                if option is None:
                    option = next((o for o in options if o.get("kind") == "allow_always"), None)
                if not option or not option.get("optionId"):
                    raise RuntimeError(f"{self.label} permission request has no allow option")
                self.send(
                    {
                        "jsonrpc": "2.0",
                        "id": event["id"],
                        "result": {
                            "outcome": {"outcome": "selected", "optionId": option["optionId"]}
                        },
                    }
                )
            elif "method" in event and "id" in event:
                self.send(
                    {
                        "jsonrpc": "2.0",
                        "id": event["id"],
                        "error": {"code": -32601, "message": "Unsupported client method"},
                    }
                )
                raise RuntimeError(f"{self.label} requested an unsupported client capability")
            elif event.get("id") == request_id:
                if "error" in event:
                    err = event["error"]
                    err_payload = err if isinstance(err, dict) else {"message": str(err)}
                    raise ACPTurnError(
                        f"{self.label} ACP rejected {method}",
                        err_payload,
                    )
                result = event.get("result")
                if not isinstance(result, dict):
                    raise RuntimeError(f"{self.label} ACP returned a malformed result")
                return result
            elif event.get("method") == "session/update":
                update = event.get("params", {}).get("update", {})
                if isinstance(update, dict):
                    self.protocol_log.write(
                        json.dumps(
                            {
                                "event": "session/update",
                                "type": update.get("sessionUpdate"),
                                "status": update.get("status"),
                            }
                        )
                        + "\n"
                    )
                    self.protocol_log.flush()
            else:
                raise RuntimeError(f"Unexpected {self.label} ACP frame or response identity")

    def close(self, sid: str | None = None) -> None:
        try:
            if sid and self.child.poll() is None:
                self.request("session/close", {"sessionId": sid}, timeout=5.0)
        except (RuntimeError, OSError):
            pass
        finally:
            try:
                if self.child.stdin is not None:
                    self.child.stdin.close()
            except OSError:
                pass
            try:
                self.child.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.child.pid, signal.SIGTERM)
                except OSError:
                    pass
                try:
                    self.child.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(self.child.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    self.child.wait()
            self._reader.join(timeout=1.0)
            for pipe in (self.child.stdout,):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass


def _config_map(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    options = result.get("configOptions", [])
    if not isinstance(options, list):
        return {}
    return {
        str(item["id"]): item
        for item in options
        if isinstance(item, dict) and item.get("id")
    }


def _matches_deepseek_model(current_value: Any, model: str) -> bool:
    if current_value == model:
        return True
    if isinstance(current_value, list):
        return current_value == ["deepseek-official", model]
    if isinstance(current_value, str):
        try:
            parsed = json.loads(current_value)
        except ValueError:
            return False
        return parsed == ["deepseek-official", model]
    return False


def _select_deepseek_config(
    rpc: ACPClient,
    sid: str,
    init_result: dict[str, Any],
    model: str,
    effort: str,
) -> None:
    cfg = _config_map(init_result)
    model_opt = cfg.get("model")
    if model_opt is None:
        raise RuntimeError("DeepSeek ACP did not advertise a model config option")
    if not _matches_deepseek_model(model_opt.get("currentValue"), model):
        candidates = [
            opt.get("value")
            for opt in model_opt.get("options", [])
            if isinstance(opt, dict) and _matches_deepseek_model(opt.get("value"), model)
        ]
        target_val = candidates[0] if candidates else model
        selected = rpc.request(
            "session/set_config_option",
            {"sessionId": sid, "configId": "model", "value": target_val},
        )
        cfg = _config_map(selected)
        if not _matches_deepseek_model(cfg.get("model", {}).get("currentValue"), model):
            raise RuntimeError(f"DeepSeek failed to confirm model {model}")

    effort_opt = cfg.get("reasoning_effort")
    if effort_opt is None:
        raise RuntimeError("DeepSeek ACP did not advertise reasoning_effort")
    advertised = {
        opt.get("value")
        for opt in effort_opt.get("options", [])
        if isinstance(opt, dict) and opt.get("value") is not None
    }
    if effort not in advertised:
        raise RuntimeError(f"DeepSeek does not offer reasoning_effort {effort!r}")
    selected = rpc.request(
        "session/set_config_option",
        {"sessionId": sid, "configId": "reasoning_effort", "value": effort},
    )
    options = _config_map(selected)
    if options.get("reasoning_effort", {}).get("currentValue") != effort:
        raise RuntimeError(f"DeepSeek failed to confirm reasoning_effort {effort}")


def _select_gemini_config(
    rpc: ACPClient,
    sid: str,
    model: str,
    effort: str,
) -> None:
    try:
        selected = rpc.request(
            "session/set_config_option",
            {"sessionId": sid, "configId": "model", "value": model},
        )
    except ACPTurnError as exc:
        raise RuntimeError(f"Gemini rejected model {model}") from exc
    options = _config_map(selected)
    if options.get("model", {}).get("currentValue") != model:
        raise RuntimeError(f"Gemini did not confirm model {model}")

    try:
        selected = rpc.request(
            "session/set_config_option",
            {"sessionId": sid, "configId": "thought_level", "value": effort},
        )
    except ACPTurnError as exc:
        raise RuntimeError(f"Gemini rejected thought_level {effort} for {model}") from exc
    options = _config_map(selected)
    if (
        options.get("model", {}).get("currentValue") != model
        or options.get("thought_level", {}).get("currentValue") != effort
    ):
        raise RuntimeError(f"Gemini did not confirm {model} with thought_level {effort}")


def _open_acp_session(
    rpc: ACPClient,
    *,
    backend: str,
    workspace: str,
    model: str,
    effort: str,
    mcp_server: dict[str, Any],
    saved_native_id: str | None,
) -> str:
    init = rpc.request(
        "initialize",
        {
            "protocolVersion": 1,
            "clientCapabilities": {},
            "clientInfo": {"name": "hordebash-fleet", "version": "1"},
        },
        timeout=60.0,
    )
    caps = init.get("agentCapabilities", {}).get("sessionCapabilities", {})
    if init.get("protocolVersion") != 1 or "resume" not in caps or "close" not in caps:
        raise RuntimeError(f"{backend} ACP lacks required session capabilities (resume, close)")

    params: dict[str, Any] = {
        "cwd": workspace,
        "mcpServers": [mcp_server],
    }
    if saved_native_id:
        params["sessionId"] = saved_native_id
        method = "session/resume"
    else:
        method = "session/new"

    try:
        result = rpc.request(method, params, timeout=90.0)
    except ACPTurnError as exc:
        kind = availability.classify_error(backend, exc.payload)
        if saved_native_id and kind not in ("usage_limit", "auth_required", "transient"):
            raise FleetError(
                CONTINUITY_ERROR,
                f"{backend} session/resume failed for recorded native id",
                details={"reason": "resume_rejected"},
            ) from exc
        raise

    sid = result.get("sessionId") or saved_native_id
    if not isinstance(sid, str) or not sid:
        raise RuntimeError(f"{backend} ACP returned no sessionId")
    if saved_native_id and result.get("sessionId") and result["sessionId"] != saved_native_id:
        raise FleetError(
            CONTINUITY_ERROR,
            f"{backend} returned mismatched sessionId on resume",
            details={"reason": "mismatched_session_id"},
        )

    if backend == "deepseek":
        _select_deepseek_config(rpc, sid, result, model, effort)
    else:
        _select_gemini_config(rpc, sid, model, effort)
    return sid


def _write_limit_file(
    settings: FleetSettings,
    *,
    session_id: str,
    backend: str,
    account_ref: str,
    binding_generation: int,
    payload: dict[str, Any] | str,
) -> Path:
    now_dt = datetime.now(timezone.utc)
    reset_dt, is_estimate = availability.reset_from(backend, payload, now=now_dt)
    limit_payload: dict[str, Any] = {
        "code": "QUOTA" if backend == "deepseek" else "usage_limit_reached",
        "reason": "usage_limit_reached",
        "is_estimate": bool(is_estimate),
    }
    if reset_dt is not None and not is_estimate:
        limit_payload["resets_at"] = int(reset_dt.timestamp())

    record = {
        "session_id": session_id,
        "backend": backend,
        "account_ref": account_ref,
        "binding_generation": binding_generation,
        "reason": "usage_limit",
        "event_id": f"acp-limit-{session_id}-{uuid.uuid4().hex[:12]}",
        "observed_at": now_dt.isoformat(),
        "payload": limit_payload,
    }
    limit_path = Path(os.path.expanduser(settings.fleet_dir)) / "limits" / f"{session_id}.json"
    return _write_private_json(limit_path, record)


def _send_turn_with_retry(
    rpc: ACPClient,
    *,
    backend: str,
    sid: str,
    text: str,
    prompt_timeout: float,
) -> None:
    last_err: ACPTurnError | RuntimeError | None = None
    for attempt_idx in range(2):
        try:
            result = rpc.request(
                "session/prompt",
                {"sessionId": sid, "prompt": [{"type": "text", "text": text}]},
                timeout=prompt_timeout,
            )
            stop_reason = result.get("stopReason")
            if stop_reason != "end_turn":
                raise ACPTurnError(
                    f"{backend} turn did not finish with end_turn (stopReason={stop_reason!r})",
                    result,
                )
            return
        except ACPTurnError as exc:
            if availability.classify_error(backend, exc.payload) == "usage_limit":
                raise
            last_err = exc
            if attempt_idx == 0 and rpc.child.poll() is None:
                continue
            raise
        except RuntimeError as exc:
            last_err = exc
            if attempt_idx == 0 and rpc.child.poll() is None:
                continue
            raise
    if last_err is not None:
        raise last_err


def _is_session_active_and_current(
    conn: sqlite3.Connection,
    session_id: str,
    binding_generation: int,
) -> bool:
    row = conn.execute(
        "SELECT s.state, s.binding_generation, r.phase "
        "FROM sessions s JOIN runs r ON r.id = s.run_id "
        "WHERE s.id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        return False
    state, gen, phase = row
    if phase != "open" or state in _CLOSED_SESSION_STATES:
        return False
    if int(gen) != binding_generation:
        return False
    return True


def _serialize_settings_for_child(settings: FleetSettings) -> dict[str, Any]:
    return {
        "fleet_dir": settings.fleet_dir,
        "db_path": settings.db_path,
        "mcp_port": settings.mcp_port,
        "web_port": settings.web_port,
        "clients": dict(settings.clients),
        "accounts": [
            {
                "ref": a.ref,
                "alias": a.alias,
                "provider": a.provider,
                "home": a.home,
                "selector": a.selector,
                "order": a.order,
                "models": list(a.models),
            }
            for a in settings.accounts
        ],
    }


def start_acp_session(
    conn: sqlite3.Connection,
    settings: FleetSettings,
    session_id: str,
    workspace: str | os.PathLike[str],
    prompt: str = "",
    *,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Start `python -m hordebash.fleet.acp_runner` detached in tmux `hordebash-fleet` `fleet-<display_id>`."""
    ctx = _load_session_context(conn, session_id)
    abs_workspace = _resolve_workspace(workspace)
    display_id = ctx["display_id"]
    tmux_session = _tmux_session_name(display_id)

    db_rows = conn.execute("PRAGMA database_list").fetchall()
    db_file = next((str(r[2]) for r in db_rows if r[1] == "main" and r[2]), "")
    db_path = db_file or os.path.abspath(os.path.expanduser(settings.db_path))

    acp_dir = Path(os.path.expanduser(settings.fleet_dir)) / "acp"
    settings_path = _write_private_json(
        acp_dir / f"{session_id}.settings.json",
        _serialize_settings_for_child(settings),
    )
    prompt_path = _write_private_bytes(
        acp_dir / f"{session_id}.prompt",
        (prompt or "").encode("utf-8"),
    )

    conv_row = conn.execute(
        "SELECT native_id FROM conversations WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    has_prior_attempt = (
        conn.execute("SELECT 1 FROM attempts WHERE session_id = ? LIMIT 1", (session_id,)).fetchone()
        is not None
    )
    resume_allowed = bool((conv_row and conv_row[0]) or has_prior_attempt)

    tmux_exe = "tmux"
    import shutil

    found_tmux = shutil.which("tmux")
    if found_tmux:
        tmux_exe = found_tmux

    def _run_tmux(*args: str, env: dict[str, str] | None = None, check: bool = True) -> Any:
        cmd = [tmux_exe, "-L", TMUX_SOCKET, *args]
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "check": False,
            "timeout": 20,
        }
        if env is not None:
            kwargs["env"] = env
        proc = runner(cmd, **kwargs)
        if check and getattr(proc, "returncode", 0) != 0:
            err = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "tmux command failed").strip()
            raise RuntimeError(err)
        return proc

    has_proc = _run_tmux("has-session", "-t", f"={tmux_session}", check=False)
    if getattr(has_proc, "returncode", 1) == 0:
        if not resume_allowed:
            raise RuntimeError(f"tmux session already exists: {tmux_session}")
        _run_tmux("kill-session", "-t", f"={tmux_session}")

    child_env = _sanitized_base_env(extra_pythonpath=True)
    child_env["HORDEBASH_FLEET_SETTINGS"] = str(settings_path)
    transport_ref_base = f"{TMUX_SOCKET}:{tmux_session}"

    argv = [
        sys.executable,
        "-m",
        "hordebash.fleet.acp_runner",
        "--db",
        db_path,
        "--session",
        session_id,
        "--workspace",
        abs_workspace,
        "--settings",
        str(settings_path),
        "--prompt-file",
        str(prompt_path),
    ]
    unset_keys = list(_STRIP_ENV_KEYS)
    for key in sorted(os.environ):
        if key.startswith("HORDEBASH_") and key not in unset_keys:
            unset_keys.append(key)
    wrapped = ["env"]
    for key in unset_keys:
        wrapped.extend(["-u", key])
    wrapped.append(f"HORDEBASH_FLEET_SETTINGS={settings_path}")
    wrapped.append(f"PYTHONPATH={child_env['PYTHONPATH']}")
    wrapped.append(f"HORDEBASH_TRANSPORT_REF={transport_ref_base}")
    wrapped.extend(argv)

    _run_tmux(
        "new-session",
        "-d",
        "-s",
        tmux_session,
        "-c",
        abs_workspace,
        "-e",
        f"HORDEBASH_FLEET_SETTINGS={settings_path}",
        "-e",
        f"PYTHONPATH={child_env['PYTHONPATH']}",
        "-e",
        f"HORDEBASH_TRANSPORT_REF={transport_ref_base}",
        "--",
        "exec " + shlex.join(wrapped),
        env=child_env,
    )
    for key, value in (
        ("HORDEBASH_AGENT_ID", ctx["session_id"]),
        ("HORDEBASH_RUN_ID", ctx["run_id"]),
        ("HORDEBASH_ROLE", ctx["role"]),
    ):
        _run_tmux("set-environment", "-t", f"={tmux_session}", key, value, check=False)

    pane_proc = _run_tmux(
        "list-panes",
        "-t",
        f"={tmux_session}:",
        "-F",
        "#{pane_id}\t#{pane_pid}",
        check=False,
    )
    pane_lines = (getattr(pane_proc, "stdout", "") or "").strip().splitlines()
    transport_ref = transport_ref_base
    if getattr(pane_proc, "returncode", 1) == 0 and pane_lines and "\t" in pane_lines[0]:
        pane_id, _pane_pid = pane_lines[0].split("\t", 1)
        if pane_id:
            transport_ref = f"{TMUX_SOCKET}:{tmux_session}:{pane_id}"

    return {
        "result": "started",
        "session_id": session_id,
        "display_id": display_id,
        "backend": ctx["backend"],
        "tmux_socket": TMUX_SOCKET,
        "tmux_session": tmux_session,
        "transport_ref": transport_ref,
    }


def run_acp_session(
    conn: sqlite3.Connection,
    settings: FleetSettings,
    *,
    session_id: str,
    workspace: str | os.PathLike[str],
    prompt: str | None = None,
    probe_fn: Callable[[Account, models.LaunchChoice], availability.Availability] | None = None,
    poll_interval: float = 1.0,
    prompt_timeout: float = 86400.0,
    max_idle_polls: int | None = None,
) -> int:
    """Run one ACP session lifecycle until idle stop, cancellation, limit (75), or error (1)."""
    ctx = _load_session_context(conn, session_id)
    abs_workspace = _resolve_workspace(workspace)
    backend = ctx["backend"]
    display_id = ctx["display_id"]
    client_cmd = settings.clients.get(backend)
    if not client_cmd:
        raise FleetError(INVALID_SETTINGS, f"missing client command for backend {backend!r}")

    has_active_accounts = (
        conn.execute(
            "SELECT 1 FROM accounts a "
            "JOIN account_profiles ap ON ap.account_id = a.id "
            "WHERE a.provider = ? AND ap.is_active = 1 LIMIT 1",
            (backend,),
        ).fetchone()
        is not None
    )
    if not has_active_accounts and any(a.provider == backend for a in settings.accounts):
        accounts.sync_inventory(conn, settings)

    choice = models.LaunchChoice(
        role=ctx["role"],
        backend=backend,
        model=ctx["model"],
        effort=ctx["effort"],
        source=ctx["model_source"],
    )
    if probe_fn is None:
        def _probe(account: Account, launch_choice: models.LaunchChoice) -> availability.Availability:
            return availability.probe(account, launch_choice, command=client_cmd)
        probe_cb = _probe
    else:
        probe_cb = probe_fn

    selection = accounts.select_account(conn, choice, probe_fn=probe_cb, run_id=ctx.get("run_id"))
    if "account" not in selection:
        raise RuntimeError(f"no eligible account for {backend}: {selection.get('result')}")

    account_ref = str(selection["account"])
    account_id, account_home = _resolve_account_details(conn, settings, account_ref, backend)

    binding_id, secret = identity.issue_binding(conn, session_id, backend)
    bindings_dir = os.path.join(os.path.expanduser(settings.fleet_dir), "bindings")
    secret_path = identity.write_secret_file(bindings_dir, binding_id, secret)
    forwarder_cmd = _forwarder_command(settings, binding_id, secret_path)
    mcp_server = {
        "name": "hordebash",
        "command": forwarder_cmd[0],
        "args": forwarder_cmd[1:],
        "env": [],
    }

    transport_ref = os.environ.get("HORDEBASH_TRANSPORT_REF") or f"acp:{os.getpid()}"
    attempt_id = _new_id()
    now_iso = _now()
    saved_native_id: str | None = None
    binding_generation: int = ctx["binding_generation"] + 1

    with _write_tx(conn):
        gen_row = conn.execute(
            "SELECT binding_generation FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if gen_row is not None:
            binding_generation = int(gen_row[0])

        conv_row = conn.execute(
            "SELECT id, native_id FROM conversations WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if conv_row is None:
            conversation_id = _new_id()
            conn.execute(
                "INSERT INTO conversations(id, run_id, session_id, backend, native_id, cwd, "
                "created_at, updated_at, revision) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, 1)",
                (conversation_id, ctx["run_id"], session_id, backend, abs_workspace, now_iso, now_iso),
            )
        else:
            conversation_id = str(conv_row[0])
            saved_native_id = str(conv_row[1]) if conv_row[1] else None
            conn.execute(
                "UPDATE conversations SET cwd = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                (abs_workspace, now_iso, conversation_id),
            )

        prior_row = conn.execute(
            "SELECT id, attempt_number FROM attempts WHERE session_id = ? ORDER BY attempt_number DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        prior_attempt_id = str(prior_row[0]) if prior_row is not None else None
        attempt_number = (int(prior_row[1]) + 1) if prior_row is not None else 1

        conn.execute(
            "UPDATE attempts SET is_current = 0, ended_at = COALESCE(ended_at, ?), "
            "end_reason = COALESCE(end_reason, 'replaced'), updated_at = ?, revision = revision + 1 "
            "WHERE session_id = ? AND is_current = 1",
            (now_iso, now_iso, session_id),
        )
        conn.execute(
            "INSERT INTO attempts(id, run_id, session_id, conversation_id, attempt_number, "
            "binding_generation, prior_attempt_id, account_id, verified_home_ref, "
            "process_identity, transport_ref, state, is_current, created_at, updated_at, revision) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'starting', 1, ?, ?, 1)",
            (
                attempt_id,
                ctx["run_id"],
                session_id,
                conversation_id,
                attempt_number,
                binding_generation,
                prior_attempt_id,
                account_id,
                account_home,
                str(os.getpid()),
                transport_ref,
                now_iso,
                now_iso,
            ),
        )
        conn.execute(
            "UPDATE sessions SET state = 'starting', updated_at = ?, revision = revision + 1 WHERE id = ?",
            (now_iso, session_id),
        )

    logs_dir = Path(os.path.expanduser(settings.fleet_dir)) / "logs"
    _ensure_private_dir(logs_dir)
    protocol_log_fd = os.open(
        logs_dir / f"acp-{session_id}.jsonl",
        os.O_WRONLY | os.O_CREAT | os.O_APPEND,
        0o600,
    )
    os.chmod(logs_dir / f"acp-{session_id}.jsonl", 0o600)
    stderr_fd = os.open(
        logs_dir / f"acp-{session_id}-stderr.log",
        os.O_WRONLY | os.O_CREAT | os.O_APPEND,
        0o600,
    )
    os.chmod(logs_dir / f"acp-{session_id}-stderr.log", 0o600)

    protocol_log = os.fdopen(protocol_log_fd, "a", encoding="utf-8")
    stderr_file = os.fdopen(stderr_fd, "a", encoding="utf-8")

    rpc: ACPClient | None = None
    sid: str | None = None
    end_reason = "stopped"
    exit_code = 0

    stop_requested = False

    def _handle_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True
        raise KeyboardInterrupt()

    prev_handlers: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            prev_handlers[sig] = signal.signal(sig, _handle_signal)

    try:
        acp_env = _build_acp_env(backend, account_home)
        rpc = ACPClient(
            client_cmd,
            abs_workspace,
            acp_env,
            protocol_log,
            stderr_file,
            label=backend,
        )
        sid = _open_acp_session(
            rpc,
            backend=backend,
            workspace=abs_workspace,
            model=ctx["model"],
            effort=ctx["effort"],
            mcp_server=mcp_server,
            saved_native_id=saved_native_id,
        )

        bound_iso = _now()
        with _write_tx(conn):
            conn.execute(
                "UPDATE conversations SET native_id = COALESCE(native_id, ?), cwd = ?, "
                "updated_at = ?, revision = revision + 1 WHERE id = ?",
                (sid, abs_workspace, bound_iso, conversation_id),
            )
            conn.execute(
                "UPDATE attempts SET state = 'bound', observed_model = ?, observed_effort = ?, "
                "heartbeat_at = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                (ctx["model"], ctx["effort"], bound_iso, bound_iso, attempt_id),
            )
            conn.execute(
                "UPDATE sessions SET state = 'bound', updated_at = ?, revision = revision + 1 WHERE id = ?",
                (bound_iso, session_id),
            )
            _record_event(
                conn,
                at=bound_iso,
                run_id=ctx["run_id"],
                action="session_bound",
                subjects=[display_id],
                data={
                    "backend": backend,
                    "binding_generation": binding_generation,
                    "attempt_number": attempt_number,
                },
            )

        gen_row = conn.execute(
            "SELECT generation FROM recipient_state WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        observed_generation = int(gen_row[0]) if gen_row is not None else 0

        raw_prompt = ctx["brief"] if prompt is None else prompt
        first_prompt = _render_first_prompt(ctx, raw_prompt, is_resume=bool(saved_native_id))

        pending_prompt: str | None = first_prompt
        idle_polls = 0
        while not stop_requested:
            if pending_prompt is not None:
                active_iso = _now()
                with _write_tx(conn):
                    conn.execute(
                        "UPDATE attempts SET state = 'active', last_activity_at = ?, heartbeat_at = ?, "
                        "updated_at = ?, revision = revision + 1 WHERE id = ?",
                        (active_iso, active_iso, active_iso, attempt_id),
                    )
                    conn.execute(
                        "UPDATE sessions SET state = 'active', updated_at = ?, revision = revision + 1 "
                        "WHERE id = ? AND state NOT IN ('cancelled', 'completed')",
                        (active_iso, session_id),
                    )

                _send_turn_with_retry(
                    rpc,
                    backend=backend,
                    sid=sid,
                    text=pending_prompt,
                    prompt_timeout=prompt_timeout,
                )
                pending_prompt = None

                idle_iso = _now()
                with _write_tx(conn):
                    conn.execute(
                        "UPDATE attempts SET state = 'idle', last_activity_at = ?, heartbeat_at = ?, "
                        "updated_at = ?, revision = revision + 1 WHERE id = ?",
                        (idle_iso, idle_iso, idle_iso, attempt_id),
                    )
                    conn.execute(
                        "UPDATE sessions SET state = 'idle', updated_at = ?, revision = revision + 1 "
                        "WHERE id = ? AND state NOT IN ('cancelled', 'completed', 'stopped')",
                        (idle_iso, session_id),
                    )

            if not _is_session_active_and_current(conn, session_id, binding_generation):
                break

            ready_res = mail.wait_ready(
                conn,
                caller_id=session_id,
                observed_generation=observed_generation,
            )
            if ready_res["ready"]:
                observed_generation = int(ready_res["generation"])
                pending_prompt = NUDGE_PROMPT
                idle_polls = 0
                continue

            idle_polls += 1
            if max_idle_polls is not None and idle_polls >= max_idle_polls:
                break
            if rpc.child.poll() is not None:
                raise RuntimeError(f"{backend} ACP exited while idle")
            time.sleep(poll_interval)
            if not _is_session_active_and_current(conn, session_id, binding_generation):
                break
        return 0
    except ACPTurnError as exc:
        kind = availability.classify_error(backend, exc.payload)
        if kind == "usage_limit":
            end_reason = "usage_limit"
            exit_code = 75
            _write_limit_file(
                settings,
                session_id=session_id,
                backend=backend,
                account_ref=account_ref,
                binding_generation=binding_generation,
                payload=exc.payload,
            )
            return 75
        end_reason = "error"
        exit_code = 1
        print(f"hordebash.fleet.acp_runner: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        end_reason = "interrupted"
        exit_code = 0
        return 0
    except FleetError:
        end_reason = "error"
        exit_code = 1
        raise
    except RuntimeError as exc:
        end_reason = "error"
        exit_code = 1
        print(f"hordebash.fleet.acp_runner: {exc}", file=sys.stderr)
        return 1
    finally:
        for sig in prev_handlers:
            signal.signal(sig, signal.SIG_IGN)
        if rpc is not None:
            rpc.close(sid)
        try:
            end_iso = _now()
            with _write_tx(conn):
                conn.execute(
                    "UPDATE attempts SET is_current = 0, state = 'stopped', "
                    "ended_at = COALESCE(ended_at, ?), end_reason = COALESCE(end_reason, ?), "
                    "updated_at = ?, revision = revision + 1 WHERE id = ? AND is_current = 1",
                    (end_iso, end_reason, end_iso, attempt_id),
                )
        except Exception:
            pass
        protocol_log.close()
        stderr_file.close()
        for sig, handler in prev_handlers.items():
            signal.signal(sig, handler)
        _ = exit_code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m hordebash.fleet.acp_runner",
        description="ACP runner for Hordebash fleet DeepSeek and Gemini sessions",
    )
    parser.add_argument("--db", required=True, help="path to the fleet SQLite store")
    parser.add_argument("--session", required=True, help="fleet session ID")
    parser.add_argument("--workspace", required=True, help="session workspace directory")
    parser.add_argument("--settings", default=None, help="optional fleet settings JSON path")
    parser.add_argument("--prompt", default=None, help="optional initial prompt text")
    parser.add_argument("--prompt-file", default=None, help="optional path to initial prompt text")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = config.load_settings(args.settings)
    prompt: str | None = args.prompt
    if args.prompt_file is not None:
        prompt = Path(args.prompt_file).read_text(encoding="utf-8")

    conn = open_fleet_store(args.db)
    try:
        return run_acp_session(
            conn,
            settings,
            session_id=args.session,
            workspace=args.workspace,
            prompt=prompt,
        )
    except FleetError as exc:
        print(f"hordebash.fleet.acp_runner: {exc.code}: {exc.message}", file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
