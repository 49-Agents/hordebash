"""How much of each account's allowance is used, for the published snapshot.

The clients know it themselves and say so without a model prompt: Codex answers `account/rateLimits/read`, `claude -p
/usage` refreshes a cache in the account's home, Gemini answers `agy usage --json`. Codex's session logs carry the same
numbers but cannot be trusted here: a rotation copies them, with the readings of the account before. Only fractions, reset
times, the time of the reading and the account's email address are taken. They stay in the publisher's memory; nothing
decides by them. The addresses reach the page only with `publish --show-emails`; Gemini and DeepSeek do not tell theirs.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import accounts, snapshot
from .config import DEFAULT_CLIENTS

LOOK_EVERY_S = 30       # at the cache Claude Code writes by itself
ASK_EVERY_S = 300       # a client with no newer reading
LOGGER = logging.getLogger("hordebash.fleet.usage")


def _iso(value: Any) -> str | None:
    """A UTC time from seconds, milliseconds or a written time."""
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
        except ValueError:
            return None
    return accounts._epoch_to_iso(value)


def _window(scope: str, percent: Any, reset: Any) -> dict[str, Any] | None:
    if isinstance(percent, bool) or not isinstance(percent, (int, float)):
        return None
    return {"scope": scope, "used_fraction": max(0.0, min(1.0, round(percent / 100, 4))), "reset_at": _iso(reset)}


def from_claude_cache(home: Path) -> tuple[str, list[dict[str, Any]]] | None:
    """What Claude Code last learned about its own limits."""
    cache = json.loads((home / ".claude.json").read_text(encoding="utf-8")).get("cachedUsageUtilization") or {}
    limits, at = cache.get("utilization") or {}, _iso(cache.get("fetchedAtMs"))
    found = [_window(scope, (limits.get(key) or {}).get("utilization"), (limits.get(key) or {}).get("resets_at"))
             for key, scope in (("five_hour", "5h"), ("seven_day", "weekly"))]
    found = [w for w in found if w]
    return (at, found) if at and found else None


def claude_email(home: Path) -> str | None:
    return (json.loads((home / ".claude.json").read_text(encoding="utf-8")).get("oauthAccount") or {}).get("emailAddress")


def codex_email(home: Path, runner: Callable[..., Any] = subprocess.run) -> str | None:
    for line in accounts.ask_codex(home, "account/read", {"refreshToken": False}, runner).splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict) and msg.get("id") == 2:
            return ((msg.get("result") or {}).get("account") or {}).get("email")
    return None


def ask_claude(home: Path, runner: Callable[..., Any] = subprocess.run) -> bool:
    """Let Claude Code refresh its cache; False once an answer took a model turn, so that it is never asked again."""
    cmd = [*shlex.split(DEFAULT_CLIENTS["claude-code"]), "-p", "/usage", "--output-format", "json", "--no-session-persistence",
           "--strict-mcp-config", "--settings", '{"disableAllHooks":true}']
    env = {k: v for k, v in accounts._clean_env().items() if not k.startswith("CLAUDE")}
    proc = runner(cmd, env={**env, "CLAUDE_CONFIG_DIR": str(home)}, cwd=str(home), stdin=subprocess.DEVNULL,
                  capture_output=True, text=True, timeout=60)
    try:
        return not json.loads(proc.stdout or "{}").get("num_turns")
    except (ValueError, AttributeError):
        return True


class Reader:
    """Keeps the newest reading of every account. `rows` never waits: clients are asked one by one beside it."""

    def __init__(self, runner: Callable[..., Any] = subprocess.run, ask: bool = True) -> None:
        self.runner, self.ask = runner, ask
        self.known: dict[str, tuple[str, str, list[dict[str, Any]]]] = {}
        self.emails: dict[str, str] = {}
        self.asked: dict[str, float] = {}
        self.muted: set[str] = set()
        self.looked = float("-inf")
        self.thread: threading.Thread | None = None

    def _keep(self, account: str, source: str, reading: tuple[str, list[dict[str, Any]]] | None) -> None:
        if reading and (account not in self.known or reading[0] >= self.known[account][0]):
            self.known[account] = (reading[0], source, reading[1])

    def _name(self, account: str, email: Any) -> None:
        if snapshot.is_email(email):
            self.emails[account] = email

    def _look(self, account: str, provider: str, home: Path) -> None:
        if provider != "claude-code":
            return
        try:
            self._name(account, claude_email(home))
            self._keep(account, "client_event", from_claude_cache(home))
        except (OSError, ValueError, AttributeError):
            pass

    def _ask(self, due: list[tuple[str, str, Path]]) -> None:
        for account, provider, home in due:
            try:
                if provider == "claude-code":
                    if not ask_claude(home, self.runner):
                        self.muted.add(account)
                    self._look(account, provider, home)
                else:
                    found = accounts.sample_usage(provider, home, runner=self.runner)
                    self._keep(account, "app_server", (datetime.now(timezone.utc).isoformat(), found) if found else None)
                    if provider == "codex":
                        self._name(account, codex_email(home, self.runner))
            except Exception:  # a client that cannot say leaves the older reading, with its age
                LOGGER.warning("usage reading failed: provider=%s", provider)

    def rows(self, conn: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
        """The newest readings as rows of the samples table. A window that has started anew since is left out."""
        try:
            homes = [(a, p, Path(os.path.expanduser(h))) for a, p, h in conn.execute(
                "SELECT a.id, a.provider, p.home_path FROM accounts a JOIN account_profiles p ON p.account_id = a.id") if h]
        except sqlite3.Error:
            return []
        clock = time.monotonic()
        if clock - self.looked >= LOOK_EVERY_S:
            self.looked = clock
            for one in homes:
                self._look(*one)
        if self.ask and not (self.thread and self.thread.is_alive()):
            fresh = lambda a: a in self.known and (now - datetime.fromisoformat(self.known[a][0])).total_seconds() < ASK_EVERY_S
            due = [h for h in homes if h[1] != "deepseek" and h[0] not in self.muted and not fresh(h[0]) and clock - self.asked.get(h[0], float("-inf")) >= ASK_EVERY_S]
            if due:
                self.asked.update({h[0]: clock for h in due})
                self.thread = threading.Thread(target=self._ask, args=(due,), daemon=True, name="usage")
                self.thread.start()
        return [{"account_id": account, "window_name": w["scope"], "used_fraction": w["used_fraction"], "reset_at": w["reset_at"], "observed_at": at, "source": source}
                for account, (at, source, windows) in list(self.known.items()) for w in windows
                if not w["reset_at"] or datetime.fromisoformat(w["reset_at"]) > now]
