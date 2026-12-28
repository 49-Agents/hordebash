"""Opt-in DeepSeek Harness ACP runner. No provider fallback or idle inference."""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import secrets
import shlex
import signal
import subprocess
import threading
import time

from .store import Store


def check_ready(command):
    if not command:
        raise ValueError('DeepSeek readiness command is missing')
    try:
        result = subprocess.run(shlex.split(command), capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError('DeepSeek readiness check timed out; no Worker was dispatched') from exc
    if result.returncode:
        # Check commands should return safe structured diagnostics, never credential values.
        try:
            body = json.loads(result.stdout)
            reason = body.get('reason', 'unavailable')
            if reason not in ('upstream_model_missing', 'upstream_unreachable', 'upstream_metadata_stale',
                              'discovery_pending', 'invalid_api_key', 'unavailable', 'shutting_down'):
                reason = 'unavailable'
        except (ValueError, AttributeError):
            reason = 'unavailable'
        raise RuntimeError(f'DeepSeek internal API is not ready ({reason}); no provider fallback is permitted')


class ACP:
    """One serialized request stream with background pipe draining and bounded waits."""
    def __init__(self, command, workspace, env, log, label='DeepSeek'):
        self.log = log
        self.label = label
        self.events = queue.Queue()
        self.serial = 0
        self.child = subprocess.Popen(shlex.split(command), cwd=workspace, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True, bufsize=1)
        self.threads = [threading.Thread(target=self._read, args=(self.child.stdout, True), daemon=True),
                        threading.Thread(target=self._read, args=(self.child.stderr, False), daemon=True)]
        for thread in self.threads:
            thread.start()

    def _read(self, pipe, protocol):
        try:
            for line in pipe:
                if protocol:
                    try:
                        event = json.loads(line)
                        if not isinstance(event, dict):
                            raise ValueError()
                        self.events.put(event)
                    except ValueError:
                        self.events.put(RuntimeError(f'Malformed {self.label} ACP output'))
                else:
                    # Never copy arbitrary native stderr (which may contain credentials).
                    self.log.write(json.dumps({'event': 'native-stderr', 'bytes': len(line.encode())}) + '\n')
                    self.log.flush()
        finally:
            if protocol:
                self.events.put(RuntimeError(f'{self.label} ACP process closed its output'))

    def send(self, frame):
        self.child.stdin.write(json.dumps(frame, ensure_ascii=False) + '\n')
        self.child.stdin.flush()

    def request(self, method, params, timeout=30):
        self.serial += 1
        request_id = self.serial
        self.send({'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params})
        end = time.monotonic() + timeout
        while True:
            try:
                event = self.events.get(timeout=max(0, end - time.monotonic()))
            except queue.Empty as exc:
                raise RuntimeError(f'{self.label} ACP timed out during {method}; inspect native session before retrying') from exc
            if isinstance(event, Exception):
                raise event
            if event.get('method') == 'session/request_permission':
                options = event.get('params', {}).get('options', [])
                option = next((o for o in options if o.get('kind') == 'allow_once'), None)
                if not option or not option.get('optionId'):
                    raise RuntimeError(f'{self.label} permission request has no allow-once option')
                self.send({'jsonrpc': '2.0', 'id': event['id'], 'result': {
                    'outcome': {'outcome': 'selected', 'optionId': option['optionId']}}})
            elif 'method' in event and 'id' in event:
                self.send({'jsonrpc': '2.0', 'id': event['id'], 'error': {
                    'code': -32601, 'message': 'Unsupported client method'}})
                raise RuntimeError(f'{self.label} requested an unsupported client capability')
            elif event.get('id') == request_id:
                if 'error' in event:
                    # Raw ACP errors may echo request payloads or credentials.
                    raise RuntimeError(f'{self.label} ACP rejected {method}; inspect the native session')
                result = event.get('result')
                if not isinstance(result, dict):
                    raise RuntimeError(f'{self.label} ACP returned a malformed result')
                return result
            elif event.get('method') == 'session/update':
                update = event.get('params', {}).get('update', {})
                # Log protocol shape and tool outcome, not prompt, thought or credential text.
                self.log.write(json.dumps({'event': 'session/update', 'type': update.get('sessionUpdate'),
                                           'status': update.get('status')}) + '\n')
                self.log.flush()
            else:
                raise RuntimeError(f'Unexpected {self.label} ACP frame or response identity')

    def open_session(self, workspace, model, saved_id=None):
        init = self.request('initialize', {'protocolVersion': 1, 'clientCapabilities': {},
                            'clientInfo': {'name': 'hordebash', 'version': '1'}})
        caps = init.get('agentCapabilities', {}).get('sessionCapabilities', {})
        if init.get('protocolVersion') != 1 or 'resume' not in caps or 'close' not in caps:
            raise RuntimeError('DeepSeek ACP lacks required session persistence capabilities')
        params = {'cwd': workspace, 'mcpServers': []}
        if saved_id:
            params['sessionId'] = saved_id
        result = self.request('session/resume' if saved_id else 'session/new', params)
        sid = result.get('sessionId', saved_id)
        if not isinstance(sid, str) or not sid or (saved_id and sid != saved_id):
            raise RuntimeError('DeepSeek returned an unexpected native session identity')
        config = {o['id']: o for o in result.get('configOptions', [])}
        expected = ['deepseek-official', model]
        try:
            actual = json.loads(config['model']['currentValue'])
            effort = config['reasoning_effort']
            advertised = {o['value'] for o in effort['options']}
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError('DeepSeek did not advertise its model and max-only effort') from exc
        if actual != expected or advertised != {'max'}:
            raise RuntimeError('DeepSeek route differs from the configured internal max-only policy')
        selected = self.request('session/set_config_option', {
            'sessionId': sid, 'configId': 'reasoning_effort', 'value': 'max'})
        options = {o['id']: o for o in selected.get('configOptions', [])}
        if options.get('reasoning_effort', {}).get('currentValue') != 'max':
            raise RuntimeError('DeepSeek failed to confirm max reasoning effort')
        return sid

    def close(self, sid=None):
        try:
            if sid and self.child.poll() is None:
                self.request('session/close', {'sessionId': sid}, timeout=5)
        except (RuntimeError, OSError):
            pass
        finally:
            try:
                self.child.stdin.close()
            except OSError:
                pass
            try:
                self.child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(self.child.pid, signal.SIGTERM)
                try:
                    self.child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(self.child.pid, signal.SIGKILL)
                    self.child.wait()
            for thread in self.threads:
                thread.join(timeout=1)
            self.child.stdout.close()
            self.child.stderr.close()


def run(args):
    from .cli import bootstrap_message, envelope, helper, LUNA_REPORTING_POLICY, state_lock, local_config
    from .worker_policy import extra_prompt
    store = Store(args.state)
    rpc = None
    sid = None
    notification = None
    log = None
    locked = False
    lock = state_lock(store, 'deepseek-' + args.luna_id, blocking=False)

    def stop(signum, frame):
        raise KeyboardInterrupt()

    handlers = {s: signal.signal(s, stop) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        lock.__enter__()
        locked = True
        actor = store.agent(args.luna_id)
        if actor['executor_backend'] != 'deepseek' or actor['reasoning_effort'] != 'max' or actor['review_loop']:
            raise ValueError('Actor is not configured for the max-only DeepSeek executor')
        if actor['deepseek_turn_state'] in ('dispatching', 'uncertain'):
            raise RuntimeError('DeepSeek has an unresolved turn; use resolve-deepseek-turn after inspecting it')
        check_ready(actor['deepseek_check_command'])
        thread = store.thread_for_luna(actor['id'])
        token = secrets.token_hex(32)
        store.db.execute('UPDATE agents SET deepseek_binding_token=?,runtime_error=NULL WHERE id=?', (token, actor['id']))
        store.db.commit()
        env = {k: v for k, v in os.environ.items() if not k.startswith('HORDEBASH_') and k not in (
            'CODEX_THREAD_ID', 'CLAUDECODE', 'CLAUDE_CODE_SESSION_ID')}
        env.update(HORDEBASH_STATE=str(store.path), HORDEBASH_WORKER_ID=actor['id'], HORDEBASH_LUNA_ID=actor['id'],
                   HORDEBASH_RUN_ID=thread['run_id'], HORDEBASH_DEEPSEEK_BINDING_TOKEN=token,
                   CODEX_HOME=actor['codex_home'], DSH_PERMISSION_MODE='danger-full-access', DSH_TELEMETRY_DISABLED='1')
        directory = store.path.parent / 'deepseek-runtime'
        directory.mkdir(mode=0o700, exist_ok=True)
        log = os.fdopen(os.open(directory / (actor['id'] + '.jsonl'), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), 'a')
        rpc = ACP(actor['command'], actor['workspace'], env, log)
        sid = rpc.open_session(actor['workspace'], actor['model'], actor['deepseek_session_id'])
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
                    raise RuntimeError('DeepSeek ACP exited while idle')
                time.sleep(2)
                continue
            if notification and not store.notification_dispatching(actor['id'], notification['notification_id']):
                continue
            prompt = bootstrap_message({'luna_id': actor['id'], 'run_id': thread['run_id'], 'thread_id': thread['id']}, store) if initial else (
                LUNA_REPORTING_POLICY + extra_prompt(local_config(store.path)) + '\nRun ' + helper(store) + ' inbox next; process only outstanding instructions. Remain silent if empty.')
            if notification:
                prompt += '\n' + envelope(store, notification)
            store.db.execute("UPDATE agents SET deepseek_turn_state='dispatching',deepseek_turn_kind=? WHERE id=?", ('bootstrap' if initial else 'inbox', actor['id']))
            store.db.commit()
            result = rpc.request('session/prompt', {'sessionId': sid, 'prompt': [{'type': 'text', 'text': prompt}]}, timeout=86400)
            if result.get('stopReason') != 'end_turn':
                raise RuntimeError('DeepSeek prompt did not finish normally; inspect native session before resuming')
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
        message = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else 'DeepSeek runner stopped; inspect native session before resuming'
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


def resolve_turn(args):
    from .cli import require_astra, state_lock, output
    from .tmux import alive
    store = Store(args.state)
    try:
        actor = store.agent(args.luna_id)
        thread = store.thread_for_luna(actor['id'])
        require_astra(store, thread['id'])
        if actor['executor_backend'] not in ('deepseek', 'gemini'):
            raise ValueError('Actor is not a DeepSeek or Gemini worker')
        if alive(actor['tmux_session'], actor['tmux_socket']):
            raise ValueError('Stop the Worker before reconciling its turn')
        with state_lock(store, actor['executor_backend'] + '-' + actor['id'], blocking=False):
            if actor['deepseek_turn_state'] not in ('uncertain', 'dispatching'):
                raise ValueError('The turn is not awaiting reconciliation')
            if args.delivered and actor['deepseek_turn_kind'] == 'bootstrap':
                store.db.execute('UPDATE agents SET bootstrap_sent=1 WHERE id=?', (actor['id'],))
            store.db.execute("UPDATE inbox_notifications SET state=?,claimed_at=NULL,error=NULL WHERE recipient_id=? AND state IN ('dispatching','uncertain')", ('pending' if args.retry else 'sent', actor['id']))
            store.db.execute('UPDATE agents SET deepseek_turn_state=NULL,deepseek_turn_kind=NULL,runtime_error=NULL WHERE id=?', (actor['id'],))
            store.db.commit()
            output({'worker_id': actor['id'], 'state': 'retry' if args.retry else 'delivered'})
    finally:
        store.close()
