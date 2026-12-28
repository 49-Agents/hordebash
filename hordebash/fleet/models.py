"""Fixed fleet model catalog and immutable launch-choice resolution."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

from hordebash.fleet.errors import FleetError, INVALID_ARGUMENT, MODEL_UNAVAILABLE

ROLES = ("manager", "planner", "worker")


@dataclass(frozen=True)
class ModelEntry:
    backend: str
    model: str
    efforts: tuple[str, ...]
    default_effort: str
    aliases: tuple[str, ...]


@dataclass(frozen=True)
class LaunchChoice:
    role: str
    backend: str
    model: str
    effort: str
    source: str


_CODEX_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_CLAUDE_EFFORTS = ("medium", "high", "xhigh", "max")

CATALOG: tuple[ModelEntry, ...] = (
    ModelEntry("codex", "gpt-6.3-astra", _CODEX_EFFORTS, "xhigh", ()),
    ModelEntry("codex", "gpt-6.1-terra", _CODEX_EFFORTS, "max", ()),
    ModelEntry("codex", "gpt-6.1-sol", _CODEX_EFFORTS, "max", ()),
    ModelEntry("codex", "gpt-6-luna", _CODEX_EFFORTS, "max", ()),
    ModelEntry("claude-code", "claude-opus-5-6", _CLAUDE_EFFORTS, "xhigh", ()),
    ModelEntry("claude-code", "claude-sonnet-5-6", _CLAUDE_EFFORTS, "xhigh", ()),
    ModelEntry("gemini", "gemini-4-hydrogen", ("low", "medium", "high", "xhigh"), "high", ()),
    ModelEntry("gemini", "gemini-4-neon", ("low", "medium", "high", "xhigh"), "high", ()),
    ModelEntry("gemini", "gemini-4-carbon", ("low", "medium", "high"), "high", ()),
    ModelEntry("deepseek", "deepseek-harness", ("max",), "max", ("deepseek",)),
)

ROLE_DEFAULTS = {
    "worker": ("claude-code", "claude-sonnet-5-6", "high"),
    "planner": ("claude-code", "claude-opus-5-6", "xhigh"),
}

# Owners who use another client set the role defaults by exact model ID, e.g. HORDEBASH_PLANNER_MODEL=gpt-6.3-astra.
DEFAULT_MODEL_ENV = {"planner": "HORDEBASH_PLANNER_MODEL", "worker": "HORDEBASH_WORKER_MODEL"}

_BY_MODEL = {entry.model: entry for entry in CATALOG}
_BY_ALIAS = {alias: entry for entry in CATALOG for alias in entry.aliases}


# A newly released exact model ID runs on its own client without waiting for a catalog edit.
# Only the exact name is used (never a similar one); the account probe still checks it really exists.
_NEW_MODEL_PATTERNS = (
    (re.compile(r"^claude-(opus|sonnet|haiku)-\d+-\d+$"), "claude-code", _CLAUDE_EFFORTS, "xhigh"),
    (re.compile(r"^gpt-\d+(\.\d+)?-[a-z]+$"), "codex", _CODEX_EFFORTS, "xhigh"),
    (re.compile(r"^gemini-\d+(\.\d+)?-[a-z]+$"), "gemini", ("low", "medium", "high", "xhigh"), "high"),
)


# Older Claude models that Hordebash no longer starts, even by exact ID.
RETIRED_MODELS = frozenset({"claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"})


def _new_exact_model(name: str) -> ModelEntry | None:
    if name in RETIRED_MODELS:
        return None
    for pattern, backend, efforts, default_effort in _NEW_MODEL_PATTERNS:
        if pattern.match(name):
            return ModelEntry(backend, name, efforts, default_effort, ())
    return None


DEEPSEEK_UNSUPPORTED = (
    "DeepSeek is not supported in this release of Hordebash. The DeepSeek route needs a separate DeepSeek harness "
    "(the `deep` command) that Hordebash does not ship. Use a Claude Code or Codex model instead."
)


def deepseek_harness_present() -> bool:
    """True when the configured DeepSeek client command exists on this machine."""
    import shlex
    import shutil

    from hordebash.fleet import config

    try:
        command = config.load_settings().clients.get("deepseek") or config.DEFAULT_CLIENTS["deepseek"]
        parts = shlex.split(command)
    except (FleetError, ValueError):
        return False
    return bool(parts) and shutil.which(parts[0]) is not None


def check_supported(choice: LaunchChoice) -> None:
    """Refuse a DeepSeek start with one clear error when the separate harness is not installed."""
    if choice.backend == "deepseek" and not deepseek_harness_present():
        raise FleetError(MODEL_UNAVAILABLE, DEEPSEEK_UNSUPPORTED,
                         details={"requested": choice.model, "unsupported": "deepseek-harness-missing"})


def resolve(role: str, model: str | None = None, effort: str | None = None) -> LaunchChoice:
    """Resolve a launch request to one fixed backend, model, and effort.

    Unknown models never fall back to a similar name or another backend.
    """
    if role not in ROLES:
        raise FleetError(INVALID_ARGUMENT, f"unknown role: {role!r}")
    if effort is not None and not isinstance(effort, str):
        raise FleetError(INVALID_ARGUMENT, "effort must be a string")
    if model is None and os.environ.get(DEFAULT_MODEL_ENV.get(role, ""), "").strip():
        chosen = resolve(role, os.environ[DEFAULT_MODEL_ENV[role]].strip(), effort)
        return LaunchChoice(role=role, backend=chosen.backend, model=chosen.model, effort=chosen.effort,
                            source="default")
    if model is None:
        default = ROLE_DEFAULTS.get(role)
        if default is None:
            raise FleetError(INVALID_ARGUMENT, "the manager role has no default model; name a model")
        entry = _BY_MODEL[default[1]]
        chosen_effort = default[2] if effort is None else effort
        if effort is not None and effort not in entry.efforts:
            raise FleetError(INVALID_ARGUMENT,
                             f"effort {effort!r} is not allowed for model {entry.model!r}")
        return LaunchChoice(role=role, backend=entry.backend, model=entry.model, effort=chosen_effort,
                            source="default")
    if not isinstance(model, str):
        raise FleetError(MODEL_UNAVAILABLE, "model must be a string", details={"requested": model})
    name = model.lower()
    entry = _BY_MODEL.get(name) or _BY_ALIAS.get(name) or _new_exact_model(name)
    if entry is None:
        raise FleetError(MODEL_UNAVAILABLE, f"unknown model: {model!r}", details={"requested": model})
    chosen_effort = entry.default_effort if effort is None else effort
    if effort is not None and effort not in entry.efforts:
        raise FleetError(INVALID_ARGUMENT, f"effort {effort!r} is not allowed for model {entry.model!r}")
    return LaunchChoice(role=role, backend=entry.backend, model=entry.model, effort=chosen_effort,
                        source="named")


def catalog_view() -> list[dict]:
    """Catalog entries for the hordebash_catalog tool, in catalog order."""
    defaults_by_model: dict[str, list[str]] = {}
    # Each row names the roles whose omitted-model default is this entry.
    for role, (_backend, model_id, _effort) in ROLE_DEFAULTS.items():
        defaults_by_model.setdefault(model_id, []).append(role)
    return [
        {
            "backend": entry.backend,
            "model": entry.model,
            "efforts": list(entry.efforts),
            "default_effort": entry.default_effort,
            "default_for": defaults_by_model.get(entry.model, []),
        }
        for entry in CATALOG
    ]
