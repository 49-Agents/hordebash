"""Opt-in, read-only DeepSeek diagnostics; never copy transcript content."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import threading


def summarize_events(lines):
    result = {"available": True, "rate_limit_retries": 0,
              "turn_rate_limit_retries": 0, "turn_retry_backoff_seconds": 0,
              "observed_activity": "unknown", "observed_at": None}
    total = 0
    for line in lines:
        total += len(line)
        if total > 64 * 1024 * 1024 or len(line) > 2 * 1024 * 1024:
            return {"available": False, "reason": "transcript_scan_limit"}
        try:
            event = json.loads(line)
        except ValueError:
            continue  # A live transcript can end with a partial record.
        kind, data = event.get("type"), event.get("data", {})
        result["observed_at"] = event.get("time", result["observed_at"])
        if kind == "turn/start":
            result.update(turn_rate_limit_retries=0, turn_retry_backoff_seconds=0,
                          observed_activity="running")
        elif kind == "llm/retry":
            failure = data.get("failure", {})
            if failure.get("status") == 429 or failure.get("code") == "RATE_LIMIT":
                result["rate_limit_retries"] += 1
                result["turn_rate_limit_retries"] += 1
                result["turn_retry_backoff_seconds"] += data.get("delayMs", 0) / 1000
                result["observed_activity"] = "waiting_for_capacity"
            else:
                result["observed_activity"] = "retrying_provider_request"
        elif kind in ("step/start", "assistant/message", "tool/call", "tool/result"):
            result["observed_activity"] = "running"
        elif kind == "turn/end":
            result["observed_activity"] = data.get("reason", {}).get("kind", "ended")
    return result


def deepseek_status(session_id):
    if not session_id:
        return {"available": False, "reason": "session_not_bound"}
    try:
        config_path = Path(os.environ.get("DEEP_LAUNCHER_CONFIG", "~/.config/hordebash/deepseek-launcher.json")).expanduser()
        config = json.loads(config_path.read_text())
        root = Path(config["dsh_home"]).expanduser() / "sessions"
        # Match the exact saved identity, never a latest/replacement session.
        paths = [p / session_id / "session.v3.jsonl.zstd" for p in root.iterdir() if p.is_dir()]
        paths = [p for p in paths if p.is_file()]
        if len(paths) != 1:
            return {"available": False, "reason": "native_transcript_unavailable"}
        with subprocess.Popen(["zstd", "-dc", str(paths[0])], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True) as process:
            timer = threading.Timer(5, process.kill)
            timer.start()
            try:
                lines = iter(lambda: process.stdout.readline(2 * 1024 * 1024 + 1), "")
                result = summarize_events(lines)
                if not result["available"]:
                    process.kill()
                result["snapshot_complete"] = process.wait() == 0
                return result
            finally:
                timer.cancel()
    except (OSError, ValueError, KeyError, TypeError):
        return {"available": False, "reason": "native_diagnostics_unavailable"}
