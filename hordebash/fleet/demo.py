"""`hordebash fleet demo`: show the fleet page with made-up data. Needs no account, no AI client and no fleet server."""
from __future__ import annotations

import json
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import snapshot
from .viewer import DEFAULT_VIEW_HOST, DEFAULT_VIEW_PORT, view

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
DEMO_FIXTURES = ("launch", "fictional", "large", "stale")
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _shift(value: Any, delta: timedelta) -> Any:
    if isinstance(value, dict):
        return {key: _shift(item, delta) for key, item in value.items()}
    if isinstance(value, list):
        return [_shift(item, delta) for item in value]
    if isinstance(value, str) and _ISO.match(value):
        moved = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) + delta
        return moved.strftime("%Y-%m-%dT%H:%M:%SZ")
    return value


def demo_snapshot(name: str = "launch", now: datetime | None = None) -> dict[str, Any]:
    """A bundled made-up fleet, with its times moved so that it reads as observed just now (except `stale`)."""
    if name not in DEMO_FIXTURES:
        raise ValueError(f"unknown demo fleet {name!r}; choose one of {', '.join(DEMO_FIXTURES)}")
    doc = json.loads((FIXTURES_DIR / f"{name}.json").read_text(encoding="utf-8"))
    if name != "stale":
        observed = datetime.strptime(doc["observed_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        current = (now or datetime.now(timezone.utc)).replace(microsecond=0)
        doc = _shift(doc, current - observed)
    snapshot.validate(doc)
    return doc


def write_demo(out_dir: Path, name: str = "launch", now: datetime | None = None) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "snapshot.json"
    target.write_text(json.dumps(demo_snapshot(name, now)), encoding="utf-8")
    return target


def run_demo(name: str = "launch", host: str = DEFAULT_VIEW_HOST, port: int = DEFAULT_VIEW_PORT) -> None:
    with tempfile.TemporaryDirectory(prefix="hordebash-demo-") as tmp:
        write_demo(Path(tmp), name)
        shown = f"[{host}]" if ":" in host else host
        print(f"Hordebash demo: a made-up fleet ({name}) at http://{shown}:{port}/  (Ctrl-C to stop)", flush=True)
        view(tmp, host, port)
