"""MCP tool contracts and error codes for the standalone Hordebash fleet server."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

JSON_SCHEMA_DRAFT = "https://json-schema.org/draft/2020-12/schema"

EFFORT_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")

CALLER_TOKENS: frozenset[str] = frozenset(
    {
        "M",
        "P",
        "W",
        "starter",
        "P_author",
        "W_self",
        "endpoint",
        "addressed",
        "provisional",
    }
)

ERROR_CODES: tuple[str, ...] = (
    "not_bound",
    "forbidden",
    "start_disabled",
    "model_unavailable",
    "waiting_for_usage",
    "release_required",
    "stale_release",
    "incomplete_result",
    "claim_expired",
    "idempotency_conflict",
    "continuity_error",
    "closed",
)


@dataclass(frozen=True)
class ToolContract:
    """Immutable specification for a single Hordebash fleet MCP tool."""

    name: str
    callers: frozenset[str]
    mutation: bool
    input_schema: dict[str, Any]
    output_keys: tuple[str, ...]
    summary: str


def _schema(
    properties: dict[str, dict[str, Any]],
    required: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Build a closed draft 2020-12 object JSON Schema."""
    return {
        "$schema": JSON_SCHEMA_DRAFT,
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": list(required),
    }


def _str() -> dict[str, Any]:
    return {"type": "string"}


def _int(*, minimum: int | None = None, maximum: int | None = None) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": "integer"}
    if minimum is not None:
        prop["minimum"] = minimum
    if maximum is not None:
        prop["maximum"] = maximum
    return prop


def _bool() -> dict[str, Any]:
    return {"type": "boolean"}


def _request_id() -> dict[str, Any]:
    return {"type": "string", "minLength": 1, "maxLength": 128}


def _str_array(*, min_items: int | None = None) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": "array", "items": {"type": "string"}}
    if min_items is not None:
        prop["minItems"] = min_items
    return prop


def _effort() -> dict[str, Any]:
    return {"type": "string", "enum": list(EFFORT_LEVELS)}


def _timeout() -> dict[str, Any]:
    return _int(minimum=0, maximum=50)


def _dispositions() -> dict[str, Any]:
    return {"type": "object", "additionalProperties": {"type": "string"}}


TOOLS: tuple[ToolContract, ...] = (
    ToolContract(
        name="hordebash_whoami",
        callers=frozenset({"M", "P", "W", "provisional"}),
        mutation=False,
        input_schema=_schema({}),
        output_keys=(
            "binding",
            "role",
            "run",
            "parent",
            "switch",
            "capabilities",
            "wake_mode",
        ),
        summary=(
            "Return the caller's binding, role, run, parent, start switch, "
            "capabilities, and wake mode."
        ),
    ),
    ToolContract(
        name="hordebash_open_run",
        callers=frozenset({"M"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "goal": _str(),
                "base_ref": _str(),
                "mode": _str(),
            },
            required=("request_id", "run", "goal", "base_ref", "mode"),
        ),
        output_keys=("run", "manager", "phase"),
        summary="Open a fleet run as the root Manager with a goal, base ref, and mode.",
    ),
    ToolContract(
        name="hordebash_runs",
        callers=frozenset({"M", "P", "W"}),
        mutation=False,
        input_schema=_schema(
            {
                "phase": _str(),
                "cursor": _str(),
            }
        ),
        output_keys=("run_ids", "modes", "states"),
        summary="List fleet runs matching the caller's memberships, optionally filtered by phase.",
    ),
    ToolContract(
        name="hordebash_status",
        callers=frozenset({"M", "P", "W"}),
        mutation=False,
        input_schema=_schema(
            {
                "run": _str(),
                "session": _str(),
            },
            required=("run",),
        ),
        output_keys=(
            "tree",
            "parent",
            "reviewer",
            "switches",
            "assignments",
            "activity",
            "requested_model",
            "observed_model",
            "account_aliases",
            "outstanding_decisions",
        ),
        summary=(
            "Return scoped run tree, ownership, switches, assignments, activity, "
            "models, account aliases, and outstanding decisions."
        ),
    ),
    ToolContract(
        name="hordebash_catalog",
        callers=frozenset({"M", "P", "W"}),
        mutation=False,
        input_schema=_schema(
            {
                "backend": _str(),
                "cursor": _str(),
            }
        ),
        output_keys=(
            "exact_choices",
            "efforts",
            "default_by_role",
            "known_availability",
            "observation_time",
        ),
        summary="List exact catalog models, supported efforts, role defaults, and availability.",
    ),
    ToolContract(
        name="hordebash_accounts",
        callers=frozenset({"M", "P", "W"}),
        mutation=False,
        input_schema=_schema(
            {
                "provider": _str(),
                "exact_model": _str(),
                "cursor": _str(),
            }
        ),
        output_keys=(
            "safe_aliases",
            "compatible_logins",
            "usage_windows",
            "ages",
            "bench",
            "next_reset",
        ),
        summary="List safe account aliases, compatible logins, usage windows, benches, and resets.",
    ),
    ToolContract(
        name="hordebash_start_planner",
        callers=frozenset({"starter"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "name": _str(),
                "charter": _str(),
                "base_ref": _str(),
                "workspace": _str(),
                "model": _str(),
                "effort": _effort(),
                "can_start": _bool(),
                "decision_ref": _str(),
            },
            required=("request_id", "run", "name", "charter", "base_ref"),
        ),
        output_keys=(
            "session",
            "parent_link",
            "selected_model",
            "account_state",
            "launch_receipt",
            "owner_question",
        ),
        summary="Start a planner session in a run with a charter, base ref, and optional model.",
    ),
    ToolContract(
        name="hordebash_start_worker",
        callers=frozenset({"starter"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "name": _str(),
                "brief": _str(),
                "workspace": _str(),
                "model": _str(),
                "effort": _effort(),
                "can_start": _bool(),
                "assignment": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "release": _str(),
                        "task": _str(),
                        "workspace_ref": _str(),
                    },
                    "required": ["release", "task", "workspace_ref"],
                },
                "decision_ref": _str(),
            },
            required=("request_id", "run", "name", "brief"),
        ),
        output_keys=(
            "session",
            "parent",
            "assignment",
            "reviewer",
            "model",
            "account_state",
            "receipt",
            "owner_question",
        ),
        summary="Start a worker session in a run with a brief and optional assignment and model.",
    ),
    ToolContract(
        name="hordebash_set_start",
        callers=frozenset({"M"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "session": _str(),
                "can_start": _bool(),
                "revision": _int(minimum=0),
            },
            required=("request_id", "session", "can_start", "revision"),
        ),
        output_keys=("new_switch", "effective_revision"),
        summary="Set a planner or worker session's start switch as Manager.",
    ),
    ToolContract(
        name="hordebash_model_question",
        callers=frozenset({"M", "starter"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "pending_start": _str(),
                "owner_reply_ref": _str(),
                "revision": _int(minimum=0),
            },
            required=("request_id", "pending_start"),
        ),
        output_keys=(
            "outstanding_question",
            "original_choice",
            "relay",
            "owner_decision",
            "retry_reference",
        ),
        summary="Inspect or relay an unavailable-model question and record an owner reply ref.",
    ),
    ToolContract(
        name="hordebash_publish_plan",
        callers=frozenset({"P_author"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "plan_id": _str(),
                "predecessor": _str(),
                "spec": _str(),
                "base": _str(),
                "task_graph": {"type": "array", "items": {"type": "object"}},
                "checks": {"type": "array"},
                "integration_instructions": _str(),
                "artifact_refs": _str_array(),
            },
            required=(
                "request_id",
                "spec",
                "base",
                "task_graph",
                "checks",
                "integration_instructions",
                "artifact_refs",
            ),
        ),
        output_keys=("version", "digest", "supersessions", "notification"),
        summary="Publish an immutable plan version and digest as the authoring planner.",
    ),
    ToolContract(
        name="hordebash_plan",
        callers=frozenset({"M", "P_author", "W", "starter"}),
        mutation=False,
        input_schema=_schema(
            {
                "run": _str(),
                "plan": _str(),
                "version": _str(),
                "cursor": _str(),
            },
            required=("plan",),
        ),
        output_keys=(
            "version",
            "digest",
            "release_status",
            "open_task_refs",
            "relevant_instructions",
        ),
        summary="Read a scoped plan version, digest, release status, and open task refs.",
    ),
    ToolContract(
        name="hordebash_release_plan",
        callers=frozenset({"M"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "plan": _str(),
                "exact_version": _str(),
                "digest": _str(),
            },
            required=("request_id", "plan", "exact_version", "digest"),
        ),
        output_keys=("release", "tasks", "reviewer"),
        summary="Release an exact published plan version and digest for building as Manager.",
    ),
    ToolContract(
        name="hordebash_assign",
        callers=frozenset({"M", "P_author"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "released_task": _str(),
                "worker": _str(),
                "workspace_ref": _str(),
                "revision": _int(minimum=0),
            },
            required=("request_id", "released_task", "worker", "workspace_ref"),
        ),
        output_keys=("assignment", "reviewer_link", "base", "round"),
        summary="Assign a released task to an existing waiting worker with a workspace ref.",
    ),
    ToolContract(
        name="hordebash_assignment",
        callers=frozenset({"W_self", "P", "M"}),
        mutation=False,
        input_schema=_schema(
            {
                "run": _str(),
                "assignment": _str(),
            },
            required=("assignment",),
        ),
        output_keys=(
            "version",
            "task",
            "dependencies",
            "controls",
            "workspace",
            "checks",
            "outstanding_questions",
        ),
        summary="Read an assignment's version, task, dependencies, controls, checks, and questions.",
    ),
    ToolContract(
        name="hordebash_artifact",
        callers=frozenset({"M", "P", "W"}),
        mutation=False,
        input_schema=_schema(
            {
                "run": _str(),
                "artifact_ref": _str(),
                "offset": _int(minimum=0),
                "length": _int(minimum=1),
            },
            required=("artifact_ref",),
        ),
        output_keys=("slice", "digest", "next_offset"),
        summary="Read a scoped byte/chunk slice and digest from a registered artifact ref.",
    ),
    ToolContract(
        name="hordebash_thread",
        callers=frozenset({"endpoint"}),
        mutation=False,
        input_schema=_schema(
            {
                "run": _str(),
                "link": _str(),
                "before": _str(),
                "cursor": _str(),
            },
            required=("link",),
        ),
        output_keys=("messages", "rounds", "dispositions"),
        summary="Read private messages, rounds, and dispositions on an endpoint link without claiming.",
    ),
    ToolContract(
        name="hordebash_inbox_next",
        callers=frozenset({"M", "P", "W"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "message_id": _str(),
            },
            required=("request_id",),
        ),
        output_keys=("claim", "expiry", "messages", "generation", "more"),
        summary="Claim the next batch of inbox messages or a specific message ID.",
    ),
    ToolContract(
        name="hordebash_inbox_ack",
        callers=frozenset({"M", "P", "W"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "claim": _str(),
                "ids": _str_array(min_items=1),
                "dispositions": _dispositions(),
            },
            required=("request_id", "claim", "ids", "dispositions"),
        ),
        output_keys=("handled_ids", "remaining_count", "generation"),
        summary="Acknowledge exact claimed message IDs with their dispositions.",
    ),
    ToolContract(
        name="hordebash_wait",
        callers=frozenset({"M", "P", "W"}),
        mutation=False,
        input_schema=_schema(
            {
                "run": _str(),
                "observed_generation": _int(minimum=0),
                "timeout": _timeout(),
            },
            required=("observed_generation", "timeout"),
        ),
        output_keys=(
            "ready",
            "timed_out",
            "disconnected",
            "available_count",
            "generation",
        ),
        summary="Wait up to 50 seconds for inbox availability without claiming messages.",
    ),
    ToolContract(
        name="hordebash_send",
        callers=frozenset({"endpoint"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "link": _str(),
                "body": _str(),
                "reply_id": _str(),
            },
            required=("request_id", "link", "body"),
        ),
        output_keys=("message", "sequence", "queued_wake", "consumed_id"),
        summary="Send a private message on an endpoint link and optionally consume a reply ID.",
    ),
    ToolContract(
        name="hordebash_finish",
        callers=frozenset({"P", "W"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "summary": _str(),
                "output_refs": {"type": "array", "items": {"type": "string"}},
            },
            required=("request_id", "summary"),
        ),
        output_keys=("message", "observed_state"),
        summary="Finish your work: deliver the summary and output paths to your parent, then close this session.",
    ),
    ToolContract(
        name="hordebash_ask",
        callers=frozenset({"P", "W"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "link": _str(),
                "subject_ref": _str(),
                "question": _str(),
                "affected_task_refs": _str_array(),
                "evidence": _str(),
            },
            required=("request_id", "link", "subject_ref", "question"),
        ),
        output_keys=("open_question", "addressee", "affected_work"),
        summary="Open a question on a link to the plan owner, starter, or Manager.",
    ),
    ToolContract(
        name="hordebash_answer",
        callers=frozenset({"addressed"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "question": _str(),
                "reply": _str(),
                "evidence": _str(),
                "revision": _int(minimum=0),
            },
            required=("request_id", "question", "reply"),
        ),
        output_keys=("disposition", "delivered_answer", "plan_revision_required"),
        summary="Answer an addressed question and record whether a plan revision is needed.",
    ),
    ToolContract(
        name="hordebash_report",
        callers=frozenset({"W_self"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "assignment": _str(),
                "round": _int(minimum=1),
                "release": _str(),
                "exact_output_refs": _str_array(),
                "checks": {"type": "array"},
                "limitations": _str(),
            },
            required=(
                "request_id",
                "assignment",
                "round",
                "release",
                "exact_output_refs",
                "checks",
                "limitations",
            ),
        ),
        output_keys=("report", "digest", "notice"),
        summary="Submit a frozen worker report with output refs, checks, and limitations.",
    ),
    ToolContract(
        name="hordebash_request_changes",
        callers=frozenset({"M", "P"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "plan_version": _str(),
                "report_ids": _str_array(min_items=1),
                "findings": _str(),
                "criteria": _str(),
            },
            required=("request_id", "findings", "criteria"),
        ),
        output_keys=(
            "revision_request",
            "affected_task_rounds",
            "invalidated_evidence",
            "notices",
        ),
        summary="Request plan revisions as Manager or worker corrections as planner.",
    ),
    ToolContract(
        name="hordebash_approve_result",
        callers=frozenset({"P_author"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "release": _str(),
                "digest": _str(),
                "report_manifest": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "report_id": _str(),
                            "digest": _str(),
                        },
                        "required": ["report_id", "digest"],
                    },
                },
                "combined_candidate_digest": _str(),
                "checks": {"type": "array"},
                "verdict": _str(),
            },
            required=(
                "request_id",
                "release",
                "digest",
                "report_manifest",
                "combined_candidate_digest",
                "checks",
                "verdict",
            ),
        ),
        output_keys=("closed_result", "terminal_task_ids", "notice_to_m"),
        summary="Approve and close the combined result for a release as its authoring planner.",
    ),
    ToolContract(
        name="hordebash_session_control",
        callers=frozenset({"M", "starter"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "session": _str(),
                "generation": _int(minimum=0),
                "action": {"type": "string", "enum": ["stop", "resume", "cancel"]},
                "reason_code": _str(),
                "revision": _int(minimum=0),
            },
            required=("request_id", "session", "generation", "action", "reason_code"),
        ),
        output_keys=("requested_action", "observed_state", "outstanding_effects"),
        summary="Stop, resume, or cancel a session at a binding generation.",
    ),
    ToolContract(
        name="hordebash_run_control",
        callers=frozenset({"M"}),
        mutation=True,
        input_schema=_schema(
            {
                "request_id": _request_id(),
                "run": _str(),
                "action": _str(),
                "reason": _str(),
                "revision": _int(minimum=0),
            },
            required=("request_id", "run", "action", "reason", "revision"),
        ),
        output_keys=("run_revision", "phase", "affected_sessions"),
        summary="Switch an open run to build mode or cancel the run as Manager.",
    ),
    ToolContract(
        name="hordebash_receipt",
        callers=frozenset({"M", "P", "W"}),
        mutation=False,
        input_schema=_schema(
            {
                "run": _str(),
                "original_request_id": _request_id(),
            },
            required=("original_request_id",),
        ),
        output_keys=("status", "scoped_result_reference"),
        summary="Look up the status and scoped result reference for an earlier request ID.",
    ),
)

_CONTRACTS_BY_NAME: dict[str, ToolContract] = {tool.name: tool for tool in TOOLS}

_ROLE_SPECIFIC_TOKENS: dict[str, str] = {
    "P": "P_author",
    "W": "W_self",
}
_ANY_BOUND_ROLE_TOKENS: frozenset[str] = frozenset({"endpoint", "addressed", "all"})


def contract(name: str) -> ToolContract:
    """Return the ToolContract for *name*, raising KeyError if unknown."""
    return _CONTRACTS_BY_NAME[name]


def _is_discoverable(tool: ToolContract, role: str, can_start: bool) -> bool:
    callers = tool.callers
    if role in callers:
        return True
    if "starter" in callers and (role == "M" or can_start):
        return True
    role_token = _ROLE_SPECIFIC_TOKENS.get(role)
    if role_token is not None and role_token in callers:
        return True
    return bool(callers & _ANY_BOUND_ROLE_TOKENS)


def discoverable(role: str | None, bound: bool, can_start: bool) -> list[str]:
    """Return the discoverable tool names in TOOLS order for the caller state."""
    if role not in (None, "M", "P", "W"):
        raise ValueError(f"Unsupported role: {role!r}")
    if not bound:
        return ["hordebash_whoami"]
    if role is None:
        return []
    return [
        tool.name for tool in TOOLS if _is_discoverable(tool, role, can_start)
    ]
