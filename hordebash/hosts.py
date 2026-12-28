"""Who is the Manager? Identify the conversation hosting that role, whatever the product.

A Manager is bound by (provider, native session id, home). Codex supplies
CODEX_THREAD_ID and CODEX_HOME; Claude Code supplies CLAUDE_CODE_SESSION_ID and
CLAUDE_CONFIG_DIR. Wake-up delivery differs per provider (see ``wakeup``):

* ``codex``: the watcher pushes a coalesced ``codex queue`` message.
* ``claude-code``: nothing can push into a live Claude conversation, so the
  Manager runs ``hordebash_cli.py wait`` as a background command; when it exits the
  Claude host re-invokes the conversation.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import NamedTuple
import uuid

PROVIDERS = ('codex', 'claude-code')


class Host(NamedTuple):
    provider: str
    session_id: str
    home: str


def codex_home() -> str:
    return str(Path(os.environ.get('CODEX_HOME', '~/.codex')).expanduser().resolve())


def claude_home() -> str:
    return str(Path(os.environ.get('CLAUDE_CONFIG_DIR', '~/.claude')).expanduser().resolve())


def detect_provider() -> str | None:
    """Codex wins when both are present, which keeps existing Codex Managers working."""
    if os.environ.get('CODEX_THREAD_ID'):
        return 'codex'
    if os.environ.get('CLAUDE_CODE_SESSION_ID'):
        return 'claude-code'
    return None


def manager_host(provider: str | None = None, session_id: str | None = None, *, required: bool = True) -> Host | None:
    """Resolve the current Manager host from flags, then HORDEBASH_MANAGER_PROVIDER, then the environment."""
    provider = provider or os.environ.get('HORDEBASH_MANAGER_PROVIDER') or detect_provider() or ('codex' if session_id else None)
    if provider not in PROVIDERS:
        if provider is None and not required:
            return None
        if provider is None:
            raise ValueError('No Manager session found. Run from Codex or Claude Code, or pass '
                             '--manager-provider and --manager-thread <session UUID>.')
        raise ValueError('Manager provider must be one of: ' + ', '.join(PROVIDERS))
    session_id = session_id or os.environ.get('CODEX_THREAD_ID' if provider == 'codex' else 'CLAUDE_CODE_SESSION_ID')
    if not session_id:
        if not required:
            return None
        label = 'Codex task' if provider == 'codex' else 'Claude Code session'
        raise ValueError(f'No {label} ID. Run from that host or supply --manager-thread UUID.')
    return Host(provider, str(uuid.UUID(session_id)), codex_home() if provider == 'codex' else claude_home())


def matches(agent, host: Host) -> bool:
    """True when the saved Manager row is this host's conversation."""
    if host.provider == 'codex':
        return agent['codex_thread_id'] == host.session_id and agent['codex_home'] == host.home
    return (agent['host_provider'] == host.provider and agent['host_session_id'] == host.session_id
            and agent['host_home'] == host.home)


def wakeup(host: Host, wait_command: str) -> dict:
    if host.provider == 'codex':
        return {'mode': 'push', 'via': 'codex queue',
                'instruction': 'The watcher delivers wake-ups; end your turn after handoff.'}
    return {'mode': 'background-wait', 'command': wait_command,
            'instruction': 'Start this command in the background (it blocks until a Worker reports or asks '
                           'a question, then exits and the host re-invokes you), then end your turn. '
                           'Run it again after each wake-up while Workers are still active.'}
