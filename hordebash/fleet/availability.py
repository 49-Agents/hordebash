"""Pure model availability, error classification, reset parsing, and account selection."""
from __future__ import annotations

import json
import os
import pwd
import re
import shlex
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hordebash.fleet.config import DEFAULT_CLIENTS, Account
from hordebash.fleet.models import CATALOG, LaunchChoice

_CATALOG_BY_PAIR = {(entry.backend, entry.model): entry for entry in CATALOG}

_STRIP_ENV_KEYS = frozenset({
    "CODEX_THREAD_ID",
    "CLAUDECODE",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CONFIG_DIR",
})

_DEEPSEEK_ALLOWED_REASONS = frozenset({
    "ready",
    "upstream_model_missing",
    "upstream_unreachable",
    "upstream_metadata_stale",
    "discovery_pending",
    "invalid_api_key",
    "unavailable",
    "shutting_down",
})

_URL_RE = re.compile(r"(?:https?|wss?|file)://\S+", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_SECRET_RE = re.compile(
    r"(?:Bearer\s+\S+|sk-ant-[A-Za-z0-9_-]+|sk-[A-Za-z0-9_-]{8,}|"
    r"(?:api[_-]?key|token|secret|password)\s*[=:]\s*\S+)",
    re.IGNORECASE,
)
_PREFIXED_ID_RE = re.compile(r"\b(?:user|org|acct|sess|req)-[A-Za-z0-9_-]{6,}\b")
_PATH_RE = re.compile(
    r"(?:~(?:/[^\s,'\"`)\]]+)+|/(?:home|Users|tmp|var|etc|opt|srv|root|usr)(?:/[^\s,'\"`)\]]+)+|"
    r"[A-Za-z]:\\[^\s,'\"`)\]]+)"
)

_DURATION_PART_RE = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)
_RESETS_IN_RE = re.compile(
    r"\b(?:resets?|try\s+again)\s+in\s+((?:\d+\s*[dhms]\s*)+)",
    re.IGNORECASE,
)
_TRY_AGAIN_AT_RE = re.compile(
    r"\btry\s+again\s+at\s+([^\n;]+?)(?:\.(?:\s|$)|$)",
    re.IGNORECASE,
)
_RESETS_AT_DATE_RE = re.compile(
    r"\bresets\s+(?!in\b)([^\n;]+?)(?:\.(?:\s|$)|$)",
    re.IGNORECASE,
)
_PAREN_TZ_RE = re.compile(r"\s*\(([^()]+)\)\s*$")
_TIME_ONLY_FORMATS = (
    "%I:%M:%S %p",
    "%I:%M %p",
    "%I %p",
    "%I:%M:%S%p",
    "%I:%M%p",
    "%I%p",
    "%H:%M:%S",
    "%H:%M",
)
_DATE_NO_YEAR_FORMATS = (
    "%b %d, %I:%M %p",
    "%b %d, %I:%M%p",
    "%b %d, %I %p",
    "%b %d, %I%p",
    "%b %d, %H:%M",
    "%b %d %I:%M %p",
    "%b %d %I:%M%p",
    "%b %d %I %p",
    "%b %d %I%p",
    "%b %d %H:%M",
    "%B %d, %I:%M %p",
    "%B %d, %I:%M%p",
    "%B %d, %I %p",
    "%B %d, %I%p",
    "%B %d, %H:%M",
)
_DATE_WITH_YEAR_FORMATS = (
    "%b %d, %Y, %I:%M %p",
    "%b %d, %Y %I:%M %p",
    "%b %d, %Y %I:%M%p",
    "%b %d, %Y %I %p",
    "%b %d, %Y %I%p",
    "%b %d, %Y %H:%M:%S",
    "%b %d, %Y %H:%M",
    "%b %d %Y %I:%M %p",
    "%b %d %Y %I:%M%p",
    "%b %d %Y %H:%M:%S",
    "%b %d %Y %H:%M",
    "%B %d, %Y, %I:%M %p",
    "%B %d, %Y %I:%M %p",
    "%B %d, %Y %I:%M%p",
    "%B %d, %Y %I %p",
    "%B %d, %Y %I%p",
    "%B %d, %Y %H:%M:%S",
    "%B %d, %Y %H:%M",
    "%d %b %Y %H:%M:%S",
    "%d %b %Y %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
)


@dataclass(frozen=True)
class Availability:
    """Result of a non-spending account/model availability probe."""

    account_ref: str
    available: bool | None
    reason: str
    observed_at: datetime
    evidence: str = ""


def _utc_now(now: datetime | str | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    if isinstance(now, str):
        text = now.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    raise TypeError(f"unsupported timestamp: {type(now).__name__}")


def _sanitize_evidence(text: str, limit: int = 240) -> str:
    cleaned = _SECRET_RE.sub("<redacted>", text or "")
    cleaned = _URL_RE.sub("<url>", cleaned)
    cleaned = _EMAIL_RE.sub("<email>", cleaned)
    cleaned = _UUID_RE.sub("<id>", cleaned)
    cleaned = _PREFIXED_ID_RE.sub("<id>", cleaned)
    cleaned = _PATH_RE.sub("<path>", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 3].rstrip() + "..."
    return cleaned


def _is_assistant_output(payload: dict[str, Any]) -> bool:
    if payload.get("is_assistant_text") is True or payload.get("assistant_text") is True:
        return True
    if payload.get("source") == "assistant" or payload.get("kind") == "assistant_text":
        return True
    has_error_marker = bool(
        payload.get("isApiErrorMessage")
        or payload.get("is_error")
        or payload.get("apiError")
        or payload.get("api_error")
        or payload.get("error")
        or payload.get("apiErrorParams")
    )
    if payload.get("type") == "assistant" and not has_error_marker:
        return True
    if payload.get("role") == "assistant" and not has_error_marker:
        return True
    if payload.get("type") == "result" and payload.get("is_error") is False:
        return True
    if payload.get("type") in ("item.completed", "item.started", "item.updated"):
        item = payload.get("item")
        if isinstance(item, dict) and item.get("type") != "error":
            return True
    update = payload.get("update")
    if not isinstance(update, dict) and isinstance(payload.get("params"), dict):
        update = payload["params"].get("update")
    if isinstance(update, dict) and update.get("sessionUpdate") in (
        "agent_message_chunk",
        "agent_thought_chunk",
        "plan",
    ):
        return True
    if payload.get("sessionUpdate") in ("agent_message_chunk", "agent_thought_chunk", "plan"):
        return True
    return False


def _extract_strings(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        if value.strip():
            out.append(value)
    elif isinstance(value, list):
        for item in value:
            _extract_strings(item, out)
    elif isinstance(value, dict):
        for key in ("message", "result", "detail", "details", "plan_limit_line", "message_text", "reason"):
            if key in value:
                _extract_strings(value[key], out)


def _extract_error_text(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("message", "result", "detail", "details", "plan_limit_line", "message_text", "reason"):
        if key in payload:
            _extract_strings(payload[key], parts)
    for nested_key in ("error", "apiErrorParams", "item", "data"):
        nested = payload.get(nested_key)
        if isinstance(nested, str) and nested.strip():
            parts.append(nested)
        elif isinstance(nested, dict):
            _extract_strings(nested, parts)
    return " ".join(parts)


def _parse_jsonl_events(text: str) -> list[dict[str, Any]] | None:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    events: list[dict[str, Any]] = []
    for line in lines:
        if not line.startswith("{"):
            return None
        try:
            obj = json.loads(line)
        except ValueError:
            return None
        if not isinstance(obj, dict):
            return None
        events.append(obj)
    return events


def _rate_limit_info_dict(payload: dict[str, Any]) -> dict[str, Any] | None:
    for candidate in (
        payload.get("rate_limit_info"),
        (payload.get("apiErrorParams") or {}).get("rate_limit_info")
        if isinstance(payload.get("apiErrorParams"), dict)
        else None,
        payload.get("quotaLimits"),
    ):
        if isinstance(candidate, dict):
            return candidate
    return None


def _has_usage_limit_text(lowered: str) -> bool:
    if any(
        phrase in lowered
        for phrase in (
            "usage_limit_reached",
            "usage limit reached",
            "usage limit exceeded",
            "usage limit exhausted",
            "you've hit your usage limit",
            "you've hit your weekly limit",
            "you've hit your limit",
            "out of credits",
            "credits depleted",
            "credits exhausted",
            "out of budget",
            "insufficient quota",
            "insufficient balance",
            "insufficient credit",
            "exceeded current quota",
            "quota exceeded",
            "quota exhausted",
            "quota reached",
            "individual quota reached",
            "workspace_owner_credits_depleted",
            "5-hour third-party usage limit",
        )
    ):
        return True
    if "usage limit" in lowered:
        return True
    if ("weekly limit" in lowered or "5-hour limit" in lowered) and ("resets" in lowered or "hit your" in lowered):
        return True
    if ("resource_exhausted" in lowered or "resourceexhausted" in lowered) and any(
        word in lowered for word in ("quota", "usage limit", "limit reached", "limit exceeded")
    ):
        return True
    return False


def _has_model_unavailable_text(lowered: str) -> bool:
    if any(
        phrase in lowered
        for phrase in (
            "there's an issue with the selected model",
            "unrecognized_model",
            "unknown model id",
            "unknown model",
            "model not found",
            "not supported when using codex",
            "model metadata for",
            "upstream_model_missing",
            "gemini rejected model",
            "does not offer thinking level",
            "model_not_found",
        )
    ):
        return True
    if "model" in lowered and any(
        phrase in lowered for phrase in ("does not exist", "not_found_error", "not available", "is not supported")
    ):
        return True
    return False


def _has_auth_required_text(lowered: str) -> bool:
    return any(
        phrase in lowered
        for phrase in (
            "authentication required",
            "not logged in",
            "not signed in",
            "please sign in",
            "please log in",
            "please run /login",
            "invalid_api_key",
            "invalid api key",
            "authentication_error",
            "401 unauthorized",
            "auth_required",
        )
    )


def _has_transient_text(lowered: str) -> bool:
    if any(
        phrase in lowered
        for phrase in (
            "overloaded",
            "overloaded_error",
            "timed out",
            "timeout",
            "deadline exceeded",
            "etimedout",
            "readtimeout",
            "connection error",
            "connection refused",
            "connection reset",
            "connection aborted",
            "econnrefused",
            "econnreset",
            "ehostunreach",
            "enetunreach",
            "network error",
            "socket hang up",
            "stream disconnected",
            "reconnecting",
            "upstream_unreachable",
            "upstream_metadata_stale",
            "discovery_pending",
            "shutting_down",
            "too many requests",
            "bad gateway",
            "service unavailable",
            "gateway timeout",
        )
    ):
        return True
    if re.search(r"\b(?:429|502|503|504|529)\b", lowered):
        return True
    if "rate_limit" in lowered or "rate limit" in lowered:
        return True
    return False


def _classify_event_dict(backend: str, payload: dict[str, Any]) -> str:
    if _is_assistant_output(payload):
        return "unknown"

    err_obj = payload.get("error")
    err_dict = err_obj if isinstance(err_obj, dict) else {}
    api_error = payload.get("apiError") or payload.get("api_error")
    api_error_type = payload.get("apiErrorType") or payload.get("api_error_type") or err_dict.get("type")
    api_error_status = payload.get("apiErrorStatus") or payload.get("api_error_status") or payload.get("status")
    code = payload.get("code") if payload.get("code") is not None else err_dict.get("code")
    reason = payload.get("reason")
    rate_limit_info = _rate_limit_info_dict(payload)
    text = _extract_error_text(payload)
    lowered = text.lower()

    # Backend-specific structured rules first.
    if backend == "claude-code":
        if api_error == "usage_limit_reached":
            return "usage_limit"
        if rate_limit_info and rate_limit_info.get("status") == "rejected":
            return "usage_limit"
        if api_error_type == "not_found_error" and (api_error_status == 404 or "model" in lowered):
            return "model_unavailable"
        if api_error_type == "authentication_error" or api_error_status == 401:
            return "auth_required"
        if api_error_type == "overloaded_error" or api_error_status == 529:
            return "transient"

    elif backend == "codex":
        codex_info = err_dict.get("codexErrorInfo") or payload.get("codexErrorInfo")
        if codex_info in ("UsageLimitExceeded", "usage_limit_exceeded"):
            return "usage_limit"
        rate_limits = payload.get("rate_limits") or payload.get("rateLimits")
        if isinstance(rate_limits, dict):
            if rate_limits.get("ordinaryUsageAllowed") is False or rate_limits.get("rateLimitReachedType"):
                return "usage_limit"
        if payload.get("type") in ("turn.failed", "error", "item.completed"):
            if _has_usage_limit_text(lowered):
                return "usage_limit"
            if _has_model_unavailable_text(lowered):
                return "model_unavailable"

    elif backend == "gemini":
        if code == -32000 and "authentication required" in lowered:
            return "auth_required"
        if code == -32602 and ("unknown model" in lowered or "model id" in lowered):
            return "model_unavailable"

    elif backend == "deepseek":
        if code == "QUOTA":
            return "usage_limit"
        if reason == "upstream_model_missing":
            return "model_unavailable"
        if reason == "invalid_api_key":
            return "auth_required"
        if reason in (
            "upstream_unreachable",
            "upstream_metadata_stale",
            "discovery_pending",
            "unavailable",
            "shutting_down",
        ) or code == "RATE_LIMIT":
            return "transient"

    # Generic structured/text checks.
    if _has_auth_required_text(lowered):
        return "auth_required"
    if _has_model_unavailable_text(lowered):
        return "model_unavailable"
    if _has_usage_limit_text(lowered):
        return "usage_limit"
    if _has_transient_text(lowered) or api_error_status == 429 or api_error_type == "rate_limit_error":
        return "transient"
    return "unknown"


def classify_error(backend: str, payload: dict[str, Any] | str) -> str:
    """Classify a backend error event or message string."""
    if isinstance(payload, dict):
        return _classify_event_dict(backend, payload)
    if not isinstance(payload, str):
        return "unknown"
    stripped = payload.strip()
    if not stripped:
        return "unknown"

    events = _parse_jsonl_events(stripped)
    if events is not None:
        priority = {
            "usage_limit": 4,
            "model_unavailable": 3,
            "auth_required": 2,
            "transient": 1,
            "unknown": 0,
        }
        best = "unknown"
        for event in events:
            label = _classify_event_dict(backend, event)
            if priority[label] > priority[best]:
                best = label
        return best

    lowered = stripped.lower()
    if _has_auth_required_text(lowered):
        return "auth_required"
    if _has_model_unavailable_text(lowered):
        return "model_unavailable"
    if _has_usage_limit_text(lowered):
        return "usage_limit"
    if _has_transient_text(lowered):
        return "transient"
    return "unknown"


def _epoch_to_utc(value: Any) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    seconds = float(value)
    if seconds <= 0:
        return None
    if seconds > 1e12:
        seconds /= 1000.0
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


def _extract_structured_epochs(payload: dict[str, Any]) -> list[datetime]:
    epochs: list[datetime] = []
    rate_limit_info = _rate_limit_info_dict(payload)
    if rate_limit_info:
        for key in ("resetsAt", "resets_at"):
            dt = _epoch_to_utc(rate_limit_info.get(key))
            if dt is not None:
                epochs.append(dt)
    for key in ("resetsAt", "resets_at"):
        dt = _epoch_to_utc(payload.get(key))
        if dt is not None:
            epochs.append(dt)
    rate_limits = payload.get("rate_limits") or payload.get("rateLimits")
    if isinstance(rate_limits, dict):
        for window_key in ("primary", "secondary"):
            window = rate_limits.get(window_key)
            if not isinstance(window, dict):
                continue
            used = window.get("usedPercent", window.get("used_percent"))
            if used is None or used >= 100 or rate_limits.get("ordinaryUsageAllowed") is False:
                for key in ("resetsAt", "resets_at"):
                    dt = _epoch_to_utc(window.get(key))
                    if dt is not None:
                        epochs.append(dt)
    return epochs


def _on_clock(naive: datetime, tz: ZoneInfo | timezone | None) -> datetime:
    return naive.replace(tzinfo=tz) if tz is not None else naive.astimezone()


def _parse_reset_date(expr: str, now_dt: datetime) -> datetime | None:
    candidate = expr.strip().rstrip(".,;")
    if not candidate:
        return None
    tz: ZoneInfo | timezone | None = None  # a clock time without a zone is the client's own clock: this computer's
    tz_match = _PAREN_TZ_RE.search(candidate)
    if tz_match:
        tz_name = tz_match.group(1).strip()
        candidate = candidate[: tz_match.start()].strip()
        if tz_name.upper() in ("UTC", "GMT", "Z"):
            tz = timezone.utc
        else:
            try:
                tz = ZoneInfo(tz_name)
            except ZoneInfoNotFoundError:
                return None
    else:
        for suffix in (" UTC", " GMT"):
            if candidate.upper().endswith(suffix):
                candidate = candidate[: -len(suffix)].strip()
                tz = timezone.utc
                break

    iso_candidate = candidate[:-1] + "+00:00" if candidate.endswith("Z") else candidate
    try:
        parsed = datetime.fromisoformat(iso_candidate)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=tz or timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        pass

    normalized = " ".join(candidate.split())
    for fmt in _DATE_WITH_YEAR_FORMATS:
        try:
            parsed = _on_clock(datetime.strptime(normalized, fmt), tz)
            return parsed.astimezone(timezone.utc)
        except ValueError:
            continue

    now_local = now_dt.astimezone(tz)
    for fmt in _DATE_NO_YEAR_FORMATS:
        try:
            parsed_naive = datetime.strptime(normalized, fmt)
            parsed = _on_clock(parsed_naive.replace(year=now_local.year), tz)
            if (now_local - parsed) > timedelta(days=180):
                parsed = _on_clock(parsed_naive.replace(year=now_local.year + 1), tz)
            return parsed.astimezone(timezone.utc)
        except ValueError:
            continue

    for fmt in _TIME_ONLY_FORMATS:
        try:
            parsed_time = datetime.strptime(normalized, fmt).time()
            parsed = _on_clock(datetime.combine(now_local.date(), parsed_time), tz)
            if parsed <= now_local:
                parsed = _on_clock(datetime.combine(now_local.date() + timedelta(days=1), parsed_time), tz)
            return parsed.astimezone(timezone.utc)
        except ValueError:
            continue

    return None


def _parse_reset_text(text: str, now_dt: datetime) -> datetime | None:
    dur_match = _RESETS_IN_RE.search(text)
    if dur_match:
        parts = _DURATION_PART_RE.findall(dur_match.group(1))
        if parts:
            delta_kwargs = {"days": 0, "hours": 0, "minutes": 0, "seconds": 0}
            unit_map = {"d": "days", "h": "hours", "m": "minutes", "s": "seconds"}
            for amount, unit in parts:
                delta_kwargs[unit_map[unit.lower()]] += int(amount)
            return now_dt + timedelta(**delta_kwargs)

    for pattern in (_TRY_AGAIN_AT_RE, _RESETS_AT_DATE_RE):
        date_match = pattern.search(text)
        if date_match:
            parsed = _parse_reset_date(date_match.group(1), now_dt)
            if parsed is not None:
                return parsed
    return None


def reset_from(
    backend: str,
    payload: dict[str, Any] | str,
    now: datetime | str | None = None,
) -> tuple[datetime | None, bool]:
    """Parse a usage-limit reset deadline in UTC, or estimate now + 1h for unknown limit resets."""
    now_dt = _utc_now(now)

    if isinstance(payload, dict):
        if _is_assistant_output(payload):
            return None, False
        epochs = _extract_structured_epochs(payload)
        if epochs:
            return max(epochs), False
        text = _extract_error_text(payload)
        parsed = _parse_reset_text(text, now_dt)
        if parsed is not None:
            return parsed, False
        if classify_error(backend, payload) == "usage_limit":
            return now_dt + timedelta(hours=1), True
        return None, False

    if not isinstance(payload, str) or not payload.strip():
        return None, False

    events = _parse_jsonl_events(payload.strip())
    if events is not None:
        epochs: list[datetime] = []
        texts: list[str] = []
        for event in events:
            if _is_assistant_output(event):
                continue
            epochs.extend(_extract_structured_epochs(event))
            texts.append(_extract_error_text(event))
        if epochs:
            return max(epochs), False
        for text in texts:
            parsed = _parse_reset_text(text, now_dt)
            if parsed is not None:
                return parsed, False
        if classify_error(backend, payload) == "usage_limit":
            return now_dt + timedelta(hours=1), True
        return None, False

    parsed = _parse_reset_text(payload, now_dt)
    if parsed is not None:
        return parsed, False
    if classify_error(backend, payload) == "usage_limit" or _RESETS_IN_RE.search(payload) or _TRY_AGAIN_AT_RE.search(payload):
        return now_dt + timedelta(hours=1), True
    return None, False


def _clean_env(account: Account, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("HORDEBASH_")
        and not key.startswith("ANTHROPIC_")
        and key not in _STRIP_ENV_KEYS
    }
    if extra:
        env.update(extra)
    return env


def _run_codex_model_list(
    cmd_parts: list[str],
    env: dict[str, str],
    runner: Callable[..., Any],
) -> tuple[int, str, str]:
    init_req = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"clientInfo": {"name": "hordebash-probe", "version": "1"}},
    })
    initialized = json.dumps({"jsonrpc": "2.0", "method": "initialized"})
    list_req = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "model/list", "params": {}})

    if runner is not subprocess.run:
        proc = runner(
            [*cmd_parts, "app-server"],
            input=f"{init_req}\n{initialized}\n{list_req}\n",
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        return getattr(proc, "returncode", 0), getattr(proc, "stdout", "") or "", getattr(proc, "stderr", "") or ""

    child = subprocess.Popen(
        [*cmd_parts, "app-server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
    )
    lines: list[str] = []
    try:
        assert child.stdin is not None and child.stdout is not None
        child.stdin.write(f"{init_req}\n{initialized}\n{list_req}\n")
        child.stdin.flush()
        deadline = time.monotonic() + 20.0
        req_id = 2
        while time.monotonic() < deadline:
            line = child.stdout.readline()
            if not line:
                break
            lines.append(line)
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == req_id:
                cursor = (msg.get("result") or {}).get("nextCursor")
                if cursor:
                    req_id += 1
                    child.stdin.write(
                        json.dumps({"jsonrpc": "2.0", "id": req_id, "method": "model/list", "params": {"cursor": cursor}})
                        + "\n"
                    )
                    child.stdin.flush()
                else:
                    break
        return 0, "".join(lines), ""
    finally:
        child.kill()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def _probe_codex(
    account: Account,
    choice: LaunchChoice,
    runner: Callable[..., Any],
    command: str | None,
    observed_at: datetime,
) -> Availability:
    cmd_parts = shlex.split(command or DEFAULT_CLIENTS["codex"])
    extra = {"CODEX_HOME": account.home} if account.home else {}
    env = _clean_env(account, extra)
    try:
        rc, stdout, stderr = _run_codex_model_list(cmd_parts, env, runner)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return Availability(
            account_ref=account.ref,
            available=None,
            reason="transient",
            observed_at=observed_at,
            evidence=_sanitize_evidence(f"codex model/list failed: {exc.__class__.__name__}"),
        )

    models_data: list[dict[str, Any]] = []
    saw_response = False
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        msg_id = msg.get("id")
        if msg_id is not None and msg_id >= 2:
            if "error" in msg:
                kind = classify_error("codex", msg)
                available = False if kind in ("auth_required", "model_unavailable") else None
                return Availability(
                    account_ref=account.ref,
                    available=available,
                    reason=kind,
                    observed_at=observed_at,
                    evidence=_sanitize_evidence(str((msg.get("error") or {}).get("message", kind))),
                )
            result = msg.get("result")
            if isinstance(result, dict) and isinstance(result.get("data"), list):
                saw_response = True
                models_data.extend(item for item in result["data"] if isinstance(item, dict))

    if not saw_response:
        combined = f"{stderr}\n{stdout}".strip()
        kind = classify_error("codex", combined) if combined else "transient"
        if kind == "unknown":
            kind = "transient"
        available = False if kind == "auth_required" else None
        return Availability(
            account_ref=account.ref,
            available=available,
            reason=kind,
            observed_at=observed_at,
            evidence=_sanitize_evidence(combined or f"codex model/list returned exit code {rc}"),
        )

    matched = next(
        (
            item
            for item in models_data
            if (item.get("model") == choice.model or item.get("id") == choice.model)
            and not item.get("hidden", False)
        ),
        None,
    )
    if matched is None:
        return Availability(
            account_ref=account.ref,
            available=False,
            reason="model_unavailable",
            observed_at=observed_at,
            evidence=f"codex model/list missing {choice.model}",
        )

    efforts = [
        item.get("reasoningEffort")
        for item in matched.get("supportedReasoningEfforts", [])
        if isinstance(item, dict) and item.get("reasoningEffort")
    ]
    if efforts and choice.effort not in efforts:
        return Availability(
            account_ref=account.ref,
            available=False,
            reason="model_unavailable",
            observed_at=observed_at,
            evidence=f"codex model {choice.model} does not offer effort {choice.effort}",
        )
    return Availability(
        account_ref=account.ref,
        available=True,
        reason="available",
        observed_at=observed_at,
        evidence=f"codex model/list confirmed {choice.model} ({choice.effort})",
    )


def _probe_gemini(
    account: Account,
    choice: LaunchChoice,
    runner: Callable[..., Any],
    command: str | None,
    observed_at: datetime,
) -> Availability:
    base_cmd = shlex.split(command or DEFAULT_CLIENTS["gemini"])
    agy_exe = base_cmd[0]
    real_home = Path(os.environ.get("HOME") or Path.home())
    extra: dict[str, str] = {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    if account.home:
        extra["HOME"] = account.home
    if "GIT_CONFIG_GLOBAL" not in os.environ and (real_home / ".gitconfig").is_file():
        extra["GIT_CONFIG_GLOBAL"] = str(real_home / ".gitconfig")
    if "GH_CONFIG_DIR" not in os.environ and (real_home / ".config" / "gh").is_dir():
        extra["GH_CONFIG_DIR"] = str(real_home / ".config" / "gh")
    env = _clean_env(account, extra)

    try:
        proc = runner(
            [agy_exe, "models"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return Availability(
            account_ref=account.ref,
            available=None,
            reason="transient",
            observed_at=observed_at,
            evidence=_sanitize_evidence(f"agy models failed: {exc.__class__.__name__}"),
        )

    rc = getattr(proc, "returncode", 1)
    stdout = getattr(proc, "stdout", "") or ""
    stderr = getattr(proc, "stderr", "") or ""
    if rc != 0:
        combined = f"{stderr}\n{stdout}".strip()
        kind = classify_error("gemini", combined)
        if kind == "unknown":
            kind = "transient"
        available = False if kind in ("auth_required", "model_unavailable") else None
        return Availability(
            account_ref=account.ref,
            available=available,
            reason=kind,
            observed_at=observed_at,
            evidence=_sanitize_evidence(combined or f"agy models exited {rc}"),
        )

    offered: set[str] = set()
    for line in stdout.splitlines():
        tokens = line.strip().split()
        if tokens:
            offered.add(tokens[0])

    pair_id = f"{choice.model}-{choice.effort}"
    has_effort_variants = any(tok.startswith(f"{choice.model}-") for tok in offered)
    if pair_id in offered or (choice.model in offered and not has_effort_variants):
        return Availability(
            account_ref=account.ref,
            available=True,
            reason="available",
            observed_at=observed_at,
            evidence=f"agy models confirmed {choice.model} ({choice.effort})",
        )
    return Availability(
        account_ref=account.ref,
        available=False,
        reason="model_unavailable",
        observed_at=observed_at,
        evidence=f"agy models missing {pair_id}",
    )


def _deepseek_check_cmd(command: str | None) -> list[str]:
    if command is None:
        parts = shlex.split(DEFAULT_CLIENTS["deepseek"])
    else:
        parts = shlex.split(command)
    if "--hordebash-check" in parts:
        return parts
    if "--hordebash" in parts:
        return ["--hordebash-check" if part == "--hordebash" else part for part in parts]
    return [*parts, "--hordebash-check"]


def _probe_deepseek(
    account: Account,
    choice: LaunchChoice,
    runner: Callable[..., Any],
    command: str | None,
    observed_at: datetime,
) -> Availability:
    check_cmd = _deepseek_check_cmd(command)
    extra: dict[str, str] = {}
    if account.home:
        if os.path.isfile(account.home):
            extra["DEEP_LAUNCHER_CONFIG"] = account.home
        elif os.path.isdir(account.home):
            extra["HOME"] = account.home
    elif "DEEP_LAUNCHER_CONFIG" not in os.environ and not os.path.isfile(
        os.path.expanduser("~/.config/hordebash/deepseek-launcher.json")
    ):
        try:
            pw_home = pwd.getpwuid(os.getuid()).pw_dir
        except KeyError:
            pw_home = ""
        if pw_home:
            fallback_cfg = os.path.join(pw_home, ".config", "hordebash", "deepseek-launcher.json")
            if os.path.isfile(fallback_cfg):
                extra["DEEP_LAUNCHER_CONFIG"] = fallback_cfg
    env = _clean_env(account, extra)
    try:
        proc = runner(
            check_cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return Availability(
            account_ref=account.ref,
            available=None,
            reason="transient",
            observed_at=observed_at,
            evidence=_sanitize_evidence(f"deepseek readiness check failed: {exc.__class__.__name__}"),
        )

    # Readiness JSON is parsed and never printed; map only safe reason codes.
    stdout = getattr(proc, "stdout", "") or ""
    rc = getattr(proc, "returncode", 1)
    try:
        body = json.loads(stdout)
    except ValueError:
        return Availability(
            account_ref=account.ref,
            available=None,
            reason="transient",
            observed_at=observed_at,
            evidence=f"deepseek readiness check returned invalid JSON (exit {rc})",
        )
    if not isinstance(body, dict):
        return Availability(
            account_ref=account.ref,
            available=None,
            reason="transient",
            observed_at=observed_at,
            evidence="deepseek readiness check returned non-object JSON",
        )

    ready = body.get("ready") is True and rc == 0
    raw_reason = body.get("reason", "unavailable")
    reason = raw_reason if raw_reason in _DEEPSEEK_ALLOWED_REASONS else "unavailable"
    if ready:
        return Availability(
            account_ref=account.ref,
            available=True,
            reason="available",
            observed_at=observed_at,
            evidence="deepseek readiness check returned ready",
        )
    if reason == "upstream_model_missing":
        mapped = "model_unavailable"
    elif reason == "invalid_api_key":
        mapped = "auth_required"
    else:
        mapped = "transient"
    return Availability(
        account_ref=account.ref,
        available=False,
        reason=mapped,
        observed_at=observed_at,
        evidence=f"deepseek readiness check: {reason}",
    )


def _probe_claude(account: Account, choice: LaunchChoice, observed_at: datetime) -> Availability:
    entry = _CATALOG_BY_PAIR.get((choice.backend, choice.model))
    if entry is None or choice.effort not in entry.efforts:
        return Availability(
            account_ref=account.ref,
            available=False,
            reason="model_unavailable",
            observed_at=observed_at,
            evidence=f"claude-code model {choice.model} ({choice.effort}) is outside catalog",
        )
    if account.home and os.path.isdir(account.home) and not _claude_signed_in(account.home):
        return Availability(
            account_ref=account.ref,
            available=False,
            reason="auth_required",
            observed_at=observed_at,
            evidence="claude-code is not signed in for this account; run `claude` once with this config folder",
        )
    return Availability(
        account_ref=account.ref,
        available=None,
        reason="unknown",
        observed_at=observed_at,
        evidence="no non-spending model list for claude-code",
    )


def _claude_signed_in(home: str) -> bool:
    """A Claude Code config folder holds a login when it has saved credentials or an OAuth account record.

    Only presence is checked; nothing is read from the credentials file.
    """
    if os.path.isfile(os.path.join(home, ".credentials.json")):
        return True
    try:
        with open(os.path.join(home, ".claude.json"), encoding="utf-8") as handle:
            return bool(json.load(handle).get("oauthAccount"))
    except (OSError, ValueError, AttributeError):
        return False


def probe(
    account: Account,
    choice: LaunchChoice,
    runner: Callable[..., Any] = subprocess.run,
    *,
    command: str | None = None,
    now: datetime | str | None = None,
) -> Availability:
    """Run a non-spending availability probe for one account and fixed launch choice."""
    observed_at = _utc_now(now)
    if account.provider != choice.backend:
        return Availability(
            account_ref=account.ref,
            available=False,
            reason="provider_mismatch",
            observed_at=observed_at,
            evidence=f"account provider {account.provider} does not match {choice.backend}",
        )
    if account.models and choice.model not in account.models:
        return Availability(
            account_ref=account.ref,
            available=False,
            reason="model_unavailable",
            observed_at=observed_at,
            evidence=f"model {choice.model} is not configured on account",
        )

    if choice.backend == "codex":
        return _probe_codex(account, choice, runner, command, observed_at)
    if choice.backend == "gemini":
        return _probe_gemini(account, choice, runner, command, observed_at)
    if choice.backend == "deepseek":
        return _probe_deepseek(account, choice, runner, command, observed_at)
    if choice.backend == "claude-code":
        return _probe_claude(account, choice, observed_at)
    return Availability(
        account_ref=account.ref,
        available=False,
        reason="model_unavailable",
        observed_at=observed_at,
        evidence=f"unsupported backend {choice.backend}",
    )


def _bench_deadline(entry: Any) -> datetime | None:
    if entry is None:
        return None
    if isinstance(entry, dict):
        for key in ("deadline_utc", "deadline", "resets_at", "until"):
            if entry.get(key) is not None:
                return _utc_now(entry[key])
        return None
    return _utc_now(entry)


def choose_account(
    choice: LaunchChoice,
    accounts: Iterable[Account],
    probe_fn: Callable[[Account, LaunchChoice], Availability] = probe,
    benches: dict[str, Any] | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Select the first eligible non-benched account whose probe is not False."""
    now_dt = _utc_now(now)
    benches = benches or {}

    backend_accounts = sorted(
        (account for account in accounts if account.provider == choice.backend),
        key=lambda account: (account.order, account.ref),
    )
    if not backend_accounts:
        return {"result": "model_unavailable", "evidence": ["no signed-in account"]}

    eligible: list[Account] = []
    bench_deadlines: list[datetime] = []
    for account in backend_accounts:
        deadline = _bench_deadline(benches.get(account.ref))
        if deadline is not None and deadline > now_dt:
            bench_deadlines.append(deadline)
        else:
            eligible.append(account)

    if not eligible:
        return {"result": "waiting_for_usage", "next_reset": min(bench_deadlines)}

    reasons: list[str] = []
    evidences: list[str] = []
    for account in eligible:
        avail = probe_fn(account, choice)
        if avail.available is not False:
            return {"result": "selected", "account": account, "availability": avail}
        reasons.append(avail.reason)
        evidences.append(_sanitize_evidence(avail.evidence or avail.reason))

    if bench_deadlines:
        return {"result": "waiting_for_usage", "next_reset": min(bench_deadlines)}
    if all(reason == "model_unavailable" for reason in reasons):
        return {"result": "model_unavailable", "evidence": evidences}
    return {
        "result": "unavailable",
        "reason": reasons[0] if reasons else "unavailable",
        "evidence": evidences,
    }


def owner_question(choice: LaunchChoice, evidence: Iterable[str] | str) -> dict[str, Any]:
    """Build one short, secret-free question for the owner about an unavailable model."""
    if isinstance(evidence, str):
        parts = [evidence]
    else:
        parts = [str(item) for item in evidence if str(item).strip()]
    safe_parts = [_sanitize_evidence(part) for part in parts]
    safe_evidence = "; ".join(part for part in safe_parts if part) or "no eligible account available"
    return {
        "text": (
            f"Requested model {choice.model} with effort {choice.effort} "
            f"(backend {choice.backend}) is unavailable: {safe_evidence}. "
            "Which model and effort should I use?"
        ),
        "requested": {
            "role": choice.role,
            "backend": choice.backend,
            "model": choice.model,
            "effort": choice.effort,
            "source": choice.source,
        },
    }
