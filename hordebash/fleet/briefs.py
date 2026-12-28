"""Role brief templates and deterministic renderer for Hordebash fleet sessions."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import re

from hordebash.fleet.errors import FleetError, INVALID_ARGUMENT

__all__ = [
    "BRIEF_VERSION",
    "BRIEFS_DIR",
    "EVENTS",
    "ROLES",
    "render",
]

BRIEF_VERSION = 1
BRIEFS_DIR = Path(__file__).resolve().parent / "briefs"

ROLES: tuple[str, ...] = ("manager", "planner", "worker")
EVENTS: tuple[str | None, ...] = (None, "resume", "compaction", "rotation")
_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max", "unknown"})

_ROLE_TEMPLATES: dict[str, str] = {
    "manager": "manager.md",
    "planner": "planner.md",
    "worker": "worker.md",
}
_ALLOWED_TEMPLATES = frozenset({
    "manager.md",
    "planner.md",
    "worker.md",
    "start_switch.md",
    "rotation.md",
})

_RUN_DISPLAY_RE = re.compile(r"^R[0-9]{1,8}$")
_SESSION_DISPLAY_RE = re.compile(r"^[MPW][0-9]{1,8}$")
_MODEL_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .-]{0,47}$")
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_LONG_HEX_RE = re.compile(r"\b[0-9a-fA-F]{16,}\b")

_EVENT_NOTES: dict[str, str] = {
    "resume": (
        "## Session Resume\n\n"
        "This session resumed. Check unread mail with `hordebash_inbox_next`, "
        "acknowledge handled IDs with `hordebash_inbox_ack`, and continue your "
        "pending step without redoing finished work."
    ),
    "compaction": (
        "## Context Compaction\n\n"
        "Context was compacted. Follow your role rules above, check unread mail "
        "with `hordebash_inbox_next`, and continue your pending step without "
        "redoing finished work."
    ),
}


@lru_cache(maxsize=len(_ALLOWED_TEMPLATES))
def _load_template(filename: str) -> str:
    if filename not in _ALLOWED_TEMPLATES:
        raise FleetError(INVALID_ARGUMENT, f"unknown template: {filename!r}")
    root = BRIEFS_DIR.resolve()
    path = (root / filename).resolve()
    if path.parent != root or not path.is_file():
        raise RuntimeError(f"missing brief template: {filename}")
    return path.read_text(encoding="utf-8").strip()


def _validate_display_id(value: object, field: str, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise FleetError(INVALID_ARGUMENT, f"{field} must be a valid display identifier")
    return value


def _validate_model_label(value: object) -> str:
    if not isinstance(value, str) or not _MODEL_LABEL_RE.fullmatch(value):
        raise FleetError(INVALID_ARGUMENT, "model_label must be a safe short model label")
    lower = value.lower()
    if ".." in value or lower.startswith("sk-") or _UUID_RE.search(value) or _LONG_HEX_RE.search(value):
        raise FleetError(INVALID_ARGUMENT, "model_label contains disallowed token or identifier")
    return value


def render(
    role: str,
    *,
    can_start: bool,
    run_display: str,
    session_display: str,
    parent_display: str | None,
    model_label: str,
    effort: str,
    event: str | None = None,
) -> str:
    """Render the deterministic, secret-free role brief for a fleet session."""
    if not isinstance(role, str) or role not in ROLES:
        raise FleetError(INVALID_ARGUMENT, f"unknown role: {role!r}")
    if type(can_start) is not bool:
        raise FleetError(INVALID_ARGUMENT, "can_start must be a boolean")
    if event not in EVENTS or (event is not None and not isinstance(event, str)):
        raise FleetError(INVALID_ARGUMENT, f"unknown brief event: {event!r}")

    run_id = _validate_display_id(run_display, "run_display", _RUN_DISPLAY_RE)
    session_id = _validate_display_id(session_display, "session_display", _SESSION_DISPLAY_RE)
    if parent_display is None:
        parent_id = "none"
    else:
        parent_id = _validate_display_id(parent_display, "parent_display", _SESSION_DISPLAY_RE)
        if parent_id == session_id:
            raise FleetError(INVALID_ARGUMENT, "parent_display cannot equal session_display")

    safe_model = _validate_model_label(model_label)
    if not isinstance(effort, str) or effort not in _EFFORTS:
        raise FleetError(INVALID_ARGUMENT, f"unknown effort: {effort!r}")

    header = "\n".join((
        f"Hordebash Fleet Brief (v{BRIEF_VERSION})",
        f"Run: {run_id} | Session: {session_id} | Parent: {parent_id}",
        f"Model: {safe_model} | Effort: {effort}",
    ))

    sections = [header, _load_template(_ROLE_TEMPLATES[role])]
    if can_start:
        sections.append(_load_template("start_switch.md"))
    if event == "rotation":
        sections.append(_load_template("rotation.md"))
    elif event in _EVENT_NOTES:
        sections.append(_EVENT_NOTES[event])

    return "\n\n".join(sections) + "\n"
