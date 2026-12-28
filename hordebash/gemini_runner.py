"""Opt-in Gemini (Antigravity `agy acp`) ACP runner. No model or effort fallback."""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import signal
import subprocess
import time

from .deepseek_runner import ACP
from .store import Store

NOT_READY = 'Gemini harness is not signed in or unavailable; no Worker was dispatched'
LABEL = 'Gemini'


def gemini_env(base, home):
    env = {k: v for k, v in base.items() if not k.startswith('HORDEBASH_') and k not in (
        'CODEX_THREAD_ID', 'CLAUDECODE', 'CLAUDE_CODE_SESSION_ID')}
    # agy keeps its sign-in under HOME, so HOME points at the Gemini home. Keep the
    # user's git and GitHub CLI settings visible to the Builder's shell commands.
    real_home = Path(base.get('HOME') or Path.home())
    if 'GIT_CONFIG_GLOBAL' not in env and (real_home / '.gitconfig').is_file():
        env['GIT_CONFIG_GLOBAL'] = str(real_home / '.gitconfig')
    if 'GH_CONFIG_DIR' not in env and (real_home / '.config' / 'gh').is_dir():
        env['GH_CONFIG_DIR'] = str(real_home / '.config' / 'gh')
    env.update(HOME=str(home), AGY_CLI_DISABLE_AUTO_UPDATE='true')
    return env


def check_ready(executable, env):
    """`agy models` exits non-zero without sign-in. Its output is never copied."""
    try:
        result = subprocess.run([executable, 'models'], env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise RuntimeError(NOT_READY) from exc
    if result.returncode:
        raise RuntimeError(NOT_READY)


def _options(result):
    return {o.get('id'): o for o in result.get('configOptions', []) if isinstance(o, dict)}


def open_session(rpc, workspace, model, effort, saved_id=None, system_prompt=''):
    init = rpc.request('initialize', {'protocolVersion': 1, 'clientCapabilities': {},
                       'clientInfo': {'name': 'hordebash', 'version': '1'}})
    caps = init.get('agentCapabilities', {}).get('sessionCapabilities', {})
    if init.get('protocolVersion') != 1 or 'resume' not in caps or 'close' not in caps:
        raise RuntimeError('Gemini ACP lacks required session persistence capabilities')
    params = {'cwd': workspace, 'mcpServers': []}
    if saved_id:
        params['sessionId'] = saved_id
    else:
        params['_meta'] = {'antigravity': {'systemPrompt': {'append': system_prompt}}}
    result = rpc.request('session/resume' if saved_id else 'session/new', params)
    sid = result.get('sessionId', saved_id)
    if not isinstance(sid, str) or not sid or (saved_id and sid != saved_id):
        raise RuntimeError('Gemini returned an unexpected native session identity')
    try:
        selected = rpc.request('session/set_config_option', {'sessionId': sid, 'configId': 'model', 'value': model})
    except RuntimeError as exc:
        raise RuntimeError(f'Gemini rejected model {model}; no fallback model is permitted') from exc
    options = _options(selected)
    if options.get('model', {}).get('currentValue') != model:
        raise RuntimeError(f'Gemini did not confirm model {model}; no fallback model is permitted')

    def offered(opts):
        levels = [o.get('value') for o in opts.get('thought_level', {}).get('options', []) if isinstance(o, dict)]
        return ', '.join(str(v) for v in levels) or 'none'

    try:
        selected = rpc.request('session/set_config_option', {'sessionId': sid, 'configId': 'thought_level', 'value': effort})
    except RuntimeError as exc:
        raise RuntimeError(f'Gemini model {model} does not offer thinking level {effort} '
                           f'(offered: {offered(options)}); no fallback level is permitted') from exc
    options = _options(selected)
    if (options.get('model', {}).get('currentValue') != model
            or options.get('thought_level', {}).get('currentValue') != effort):
        raise RuntimeError(f'Gemini did not confirm model {model} with thinking level {effort} '
                           f'(offered: {offered(options)}); no fallback is permitted')
    return sid


def run(args):
    from .cli import (bootstrap_message, envelope, helper, review_loop_policy, LUNA_REPORTING_POLICY,
                      state_lock, local_config)
    from .worker_policy import extra_prompt
    store = Store(args.state)
    rpc = None
    sid = None
    notification = None
    log = None
    locked = False
    lock = state_lock(store, 'gemini-' + args.luna_id, blocking=False)

    def stop(signum, frame):
        raise KeyboardInterrupt()

    handlers = {s: signal.signal(s, stop) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        lock.__enter__()
        locked = True
        actor = store.agent(args.luna_id)
        if actor['executor_backend'] != 'gemini' or actor['review_loop']:
            raise ValueError('Actor is not configured for the Gemini executor')
        if actor['deepseek_turn_state'] in ('dispatching', 'uncertain'):
            raise RuntimeError('Gemini has an unresolved turn; use resolve-deepseek-turn after inspecting it')
        config = local_config(store.path)
        home = config['defaults'].get('gemini_home')
        if not home:
            raise ValueError('Configure defaults.gemini_home')
        thread = store.thread_for_luna(actor['id'])
        token = secrets.token_hex(32)
        store.db.execute('UPDATE agents SET deepseek_binding_token=?,runtime_error=NULL WHERE id=?', (token, actor['id']))
        store.db.commit()
        env = gemini_env(os.environ, home)
        env.update(HORDEBASH_STATE=str(store.path), HORDEBASH_WORKER_ID=actor['id'], HORDEBASH_LUNA_ID=actor['id'],
                   HORDEBASH_RUN_ID=thread['run_id'], HORDEBASH_DEEPSEEK_BINDING_TOKEN=token,
                   CODEX_HOME=actor['codex_home'])
        directory = store.path.parent / 'gemini-runtime'
        directory.mkdir(mode=0o700, exist_ok=True)
        log = os.fdopen(os.open(directory / (actor['id'] + '.jsonl'), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), 'a')
        rpc = ACP(actor['command'], actor['workspace'], env, log, label=LABEL)
        system_prompt = LUNA_REPORTING_POLICY + '\n\n' + review_loop_policy(actor) + extra_prompt(config)
        sid = open_session(rpc, actor['workspace'], actor['model'], actor['reasoning_effort'],
                           actor['deepseek_session_id'], system_prompt)
        store.db.execute('UPDATE agents SET deepseek_session_id=?,deepseek_initialized=1 WHERE id=?', (sid, actor['id']))
        store.db.commit()
        while True:
            actor = store.agent(actor['id'])
            initial = not actor['bootstrap_sent']
            notification = store.db.execute("SELECT * FROM inbox_notifications WHERE recipient_id=? AND state='pending'", (actor['id'],)).fetchone()
            if not initial and not notification:
                approved = store.db.execute('SELECT approved FROM pairs WHERE luna_id=?', (actor['id'],)).fetchone()[0]
                outstanding = store.db.execute('SELECT 1 FROM messages WHERE recipient_id=? AND handled_at IS NULL AND legacy=0 LIMIT 1', (actor['id'],)).fetchone()
                if approved and not outstanding:
                    return
                if rpc.child.poll() is not None:
                    raise RuntimeError('Gemini ACP exited while idle')
                time.sleep(2)
                continue
            if notification and not store.notification_dispatching(actor['id'], notification['notification_id']):
                continue
            prompt = bootstrap_message({'luna_id': actor['id'], 'run_id': thread['run_id'], 'thread_id': thread['id']}, store) if initial else (
                LUNA_REPORTING_POLICY + extra_prompt(config) + '\nRun ' + helper(store) + ' inbox next; process only outstanding instructions. Remain silent if empty.')
            if notification:
                prompt += '\n' + envelope(store, notification)
            store.db.execute("UPDATE agents SET deepseek_turn_state='dispatching',deepseek_turn_kind=? WHERE id=?", ('bootstrap' if initial else 'inbox', actor['id']))
            store.db.commit()
            result = rpc.request('session/prompt', {'sessionId': sid, 'prompt': [{'type': 'text', 'text': prompt}]}, timeout=86400)
            if result.get('stopReason') != 'end_turn':
                raise RuntimeError('Gemini prompt did not finish normally; inspect native session before resuming')
            store.db.execute("UPDATE agents SET bootstrap_sent=1,deepseek_turn_state=NULL,deepseek_turn_kind=NULL WHERE id=?", (actor['id'],))
            store.db.commit()
            if notification:
                store.notification_result(actor['id'], notification['notification_id'], 'sent')
            notification = None
    except (Exception, KeyboardInterrupt) as exc:
        # Never automatically repeat a possibly accepted prompt after interruption.
        if not locked:
            raise
        actor = store.agent(args.luna_id)
        if actor['deepseek_turn_state'] == 'dispatching':
            store.db.execute("UPDATE agents SET deepseek_turn_state='uncertain' WHERE id=?", (actor['id'],))
        message = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else 'Gemini runner stopped; inspect native session before resuming'
        store.db.execute('UPDATE agents SET runtime_error=? WHERE id=?', (message, actor['id']))
        store.db.commit()
        if notification:
            store.notification_result(actor['id'], notification['notification_id'], 'uncertain', message)
        raise RuntimeError(message) from None
    finally:
        for sig in handlers:
            signal.signal(sig, signal.SIG_IGN)
        if rpc:
            rpc.close(sid)
        if locked:
            store.db.execute('UPDATE agents SET deepseek_binding_token=NULL WHERE id=?', (args.luna_id,))
            store.db.commit()
            lock.__exit__(None, None, None)
        if log:
            log.close()
        store.close()
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
