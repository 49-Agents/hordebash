import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from hordebash import cli
from hordebash import gemini_runner
from hordebash.store import Store

ROOT = Path(__file__).resolve().parents[1]
try:
    from . import fakeclients
except ImportError:
    import fakeclients
FAKE = r'''
import json,os,subprocess,sys
sid='native-gemini-one'
LEVELS={'gemini-4-neon':['low','medium','high','xhigh'],'gemini-4-carbon':['low','medium','high']}
state={'model':'gemini-4-neon','thought_level':'high'}
def options():
 return [{'id':'model','currentValue':state['model'],'options':[{'value':m} for m in LEVELS]},
         {'id':'thought_level','currentValue':state['thought_level'],'options':[{'value':v} for v in LEVELS[state['model']]]},
         {'id':'mode','currentValue':'default','options':[{'value':'default'}]}]
def helper(*args):
 r=subprocess.run([sys.executable,os.environ['TEST_HELPER'],'--state',os.environ['HORDEBASH_STATE'],*args],capture_output=True,text=True)
 if r.returncode: raise RuntimeError('helper rejected native identity')
 return json.loads(r.stdout)
def out(o):print(json.dumps(o),flush=True)
for line in sys.stdin:
 f=json.loads(line)
 if 'method' not in f: continue
 m=f['method'];p=f.get('params',{});result={};error=None
 append=p.get('_meta',{}).get('antigravity',{}).get('systemPrompt',{}).get('append')
 with open(os.environ['TEST_EVENTS'],'a') as e:e.write(json.dumps({'method':m,'sessionId':p.get('sessionId'),'configId':p.get('configId'),'value':p.get('value'),
   'append':append,'home':os.environ.get('HOME'),'noupdate':os.environ.get('AGY_CLI_DISABLE_AUTO_UPDATE'),
   'bootstrap':'From the user (via the review workflow):' in str(p)})+'\n')
 if m=='initialize':result={'protocolVersion':1,'agentCapabilities':{'sessionCapabilities':{'resume':{},'close':{}}}}
 elif m in ('session/new','session/resume'):result={'sessionId':sid,'configOptions':options()}
 elif m=='session/set_config_option':
  cid,val=p['configId'],p['value']
  if cid=='model' and val in LEVELS:
   state['model']=val
   if state['thought_level'] not in LEVELS[val]:state['thought_level']='high'
   result={'configOptions':options()}
  elif cid=='thought_level' and val in LEVELS[state['model']]:
   state['thought_level']=val;result={'configOptions':options()}
  else:error={'code':-32602,'message':'Thinking level "%s" is not offered'%val}
 elif m=='session/prompt':
  if os.environ.get('TEST_CRASH'):sys.exit(9)
  out({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':{'sessionUpdate':'usage_update','used':1,'size':2}}})
  out({'jsonrpc':'2.0','id':'1','method':'session/request_permission','params':{'sessionId':sid,'options':[{'optionId':'allow','kind':'allow_once'},{'optionId':'deny','kind':'reject_once'}]}})
  assert json.loads(sys.stdin.readline())['result']['outcome']['optionId']=='allow'
  helper('bind-session','--worker-id',os.environ['HORDEBASH_WORKER_ID'])
  inbox=helper('inbox','next')
  if inbox['messages']:
   for msg in inbox['messages']:
    if not msg['body'].startswith('ASTRA_APPROVED'):
     helper('send-reply','--worker-id',os.environ['HORDEBASH_WORKER_ID'],'--body','revision done','--reply-to',str(msg['id']),'--idempotency-key','reply-'+str(msg['id']))
    else:helper('inbox','acknowledge','--token',inbox['token'],'--message-id',str(msg['id']))
  else:helper('send-reply','--worker-id',os.environ['HORDEBASH_WORKER_ID'],'--body','implementation done','--idempotency-key','initial-done')
  result={'stopReason':'end_turn','usage':{}}
 if error:out({'jsonrpc':'2.0','id':f['id'],'error':error})
 else:out({'jsonrpc':'2.0','id':f['id'],'result':result})
'''


class GeminiTests(unittest.TestCase):
    def setUp(self):
        fakeclients.install(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / 'state.sqlite3'
        self.handoff = self.root / 'handoff.md'
        self.handoff.write_text('Read the synthetic fixture and report.')
        self.fake = self.root / 'fake.py'
        self.fake.write_text(FAKE)
        self.events = self.root / 'events.jsonl'
        self.events.touch()
        self.home = self.root / 'agyhome'
        self.manager = '11111111-1111-4111-8111-111111111111'
        self.runid = '22222222-2222-4222-8222-222222222222'
        self.env = {'CODEX_THREAD_ID': self.manager, 'CODEX_HOME': str(self.root / 'codex'),
                    'TEST_HELPER': str(ROOT / 'hordebash_cli.py'), 'TEST_EVENTS': str(self.events),
                    'HORDEBASH_LOCAL_CONFIG': str(self.root / 'local.json')}
        self.environment = mock.patch.dict(os.environ, self.env)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.command = shlex.join([sys.executable, str(self.fake)])
        self.defaults = {'executor_backend': 'claude-code', 'review_loop': False,
                         'gemini_command': self.command, 'gemini_home': str(self.home)}
        self.write_config()
        self.args = ['run-start', '--run-id', self.runid, '--goal', 'test', '--workspace', str(self.root),
                     '--worker-name', 'gem-test', '--handoff-file', str(self.handoff)]
        self.store = Store(self.state)
        self.addCleanup(self.store.close)

    def write_config(self):
        (self.root / 'local.json').write_text(json.dumps({'defaults': self.defaults}))

    def invoke(self, args, fail=False):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            if fail:
                with self.assertRaises(SystemExit):
                    cli.main(['--state', str(self.state), *args])
                return err.getvalue()
            self.assertEqual(cli.main(['--state', str(self.state), *args]), 0)
            return json.loads(out.getvalue())

    def create(self, extra=(), fail=False, ready=None):
        patches = [mock.patch('hordebash.cli.launch', return_value=True), mock.patch('hordebash.cli.start_watcher', return_value={}),
                   mock.patch('hordebash.cli.alive', return_value=False),
                   mock.patch('hordebash.gemini_runner.check_ready', **(ready or {'return_value': None}))]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            return self.invoke([*self.args, '--executor-backend', 'gemini', *extra], fail=fail)

    def wait(self, predicate, seconds=15):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            if predicate():
                return
            time.sleep(.05)
        self.fail('Timed out waiting for the synthetic runner')

    def start_runner(self, actor, **env):
        p = subprocess.Popen([sys.executable, str(ROOT / 'hordebash_cli.py'), '--state', str(self.state),
                              '_gemini-run', '--worker-id', actor['worker_id']],
                             env={**os.environ, 'HORDEBASH_LOCAL_CONFIG': str(self.root / 'local.json'), **env},
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        def cleanup():
            if p.poll() is None:
                p.terminate()
                try:p.wait(timeout=15)
                except subprocess.TimeoutExpired:p.kill();p.wait()
            p.stderr.close()
        self.addCleanup(cleanup)
        return p

    def read_events(self):
        return [json.loads(x) for x in self.events.read_text().splitlines()]

    def test_launch_defaults_and_columns(self):
        actor = self.create()
        self.assertEqual(actor['executor_backend'], 'gemini')
        self.assertEqual(actor['luna_model'], 'gemini-4-neon')
        self.assertEqual(actor['worker_launch_effort'], 'high')
        self.assertEqual(actor['reasoning_mode'], 'gemini-thought-level')
        self.assertFalse(actor['reviewLoop'])
        row = self.store.agent(actor['worker_id'])
        self.assertEqual((row['model'], row['reasoning_effort']), ('gemini-4-neon', 'high'))

    def test_rejections_before_actor_creation(self):
        for flags, expected in [(['--reviewLoop', 'true'], 'Gemini requires --reviewLoop false'),
                                (['--workspace-trust', 'configured'], 'require --workspace-trust trusted')]:
            self.assertIn(expected, self.create(flags, fail=True))
        self.assertIn('--gemini-command requires', self.invoke([*self.args, '--executor-backend', 'codex',
                      '--gemini-command', 'agy acp'], fail=True))
        del self.defaults['gemini_home']
        self.write_config()
        self.assertIn('Configure defaults.gemini_home', self.create(fail=True))
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM agents').fetchone()[0], 0)

    def test_readiness_failure_dispatches_nothing(self):
        error = self.create(fail=True, ready={'side_effect': RuntimeError(gemini_runner.NOT_READY)})
        self.assertIn('not signed in or unavailable; no Worker was dispatched', error)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM agents').fetchone()[0], 0)

    def test_check_ready_runs_models_and_hides_output(self):
        script = self.root / 'agy'
        script.write_text('#!/bin/sh\necho SECRET-OUT; echo SECRET-ERR >&2\n[ "$1" = models ] && exit ${AGY_EXIT:-0}\nexit 7\n')
        script.chmod(0o755)
        env = gemini_runner.gemini_env(os.environ, self.home)
        self.assertEqual(env['HOME'], str(self.home))
        self.assertEqual(env['AGY_CLI_DISABLE_AUTO_UPDATE'], 'true')
        gemini_runner.check_ready(str(script), {**env, 'AGY_EXIT': '0'})
        with self.assertRaises(RuntimeError) as caught:
            gemini_runner.check_ready(str(script), {**env, 'AGY_EXIT': '1'})
        self.assertEqual(str(caught.exception), gemini_runner.NOT_READY)
        with self.assertRaises(RuntimeError):
            gemini_runner.check_ready(str(self.root / 'missing'), env)

    def test_bootstrap_then_resume_without_system_prompt(self):
        self.defaults['worker_extra_instructions'] = 'Inspect the diff only for tiny edits.'
        self.write_config()
        actor = self.create(['--worker-model', 'gemini-4-carbon', '--worker-effort', 'medium'])
        wid, tid = actor['worker_id'], actor['thread_id']
        p = self.start_runner(actor)
        self.wait(lambda: len(self.store.messages(tid)) == 1 and self.store.agent(wid)['bootstrap_sent'])
        row = self.store.agent(wid)
        self.assertTrue(row['deepseek_initialized'])
        sid = row['deepseek_session_id']
        self.assertEqual(sid, 'native-gemini-one')
        p.terminate(); p.wait(timeout=15)
        self.assertIsNone(self.store.agent(wid)['deepseek_binding_token'])
        self.store.send(tid, actor['manager_id'], 'revise fixture', 'revision')
        resumed = self.start_runner(actor)
        self.wait(lambda: len(self.store.messages(tid)) == 3)
        self.store.approve(tid, actor['manager_id'], 'review passed', 'approve')
        resumed.wait(timeout=15); self.assertEqual(resumed.returncode, 0)
        events = self.read_events()
        new = [e for e in events if e['method'] == 'session/new']
        resume = [e for e in events if e['method'] == 'session/resume']
        self.assertEqual(len(new), 1)
        self.assertIn('reviewLoop=false', new[0]['append'])
        self.assertIn('Inspect the diff only for tiny edits.', new[0]['append'])
        self.assertEqual(len(resume), 1)
        self.assertEqual(resume[0]['sessionId'], sid)
        self.assertIsNone(resume[0]['append'])
        self.assertEqual(new[0]['home'], str(self.home))
        self.assertEqual(new[0]['noupdate'], 'true')
        configs = [(e['configId'], e['value']) for e in events if e['method'] == 'session/set_config_option']
        self.assertEqual(configs, [('model', 'gemini-4-carbon'), ('thought_level', 'medium')] * 2)
        prompts = [e for e in events if e['method'] == 'session/prompt']
        self.assertEqual(sum(e['bootstrap'] for e in prompts), 1)
        self.assertEqual(len(prompts), 3)

    def test_unoffered_effort_fails_with_clear_error(self):
        actor = self.create(['--worker-model', 'gemini-4-carbon', '--worker-effort', 'xhigh'])
        p = self.start_runner(actor)
        p.wait(timeout=20)
        self.assertNotEqual(p.returncode, 0)
        row = self.store.agent(actor['worker_id'])
        self.assertIn('gemini-4-carbon', row['runtime_error'])
        self.assertIn('xhigh', row['runtime_error'])
        self.assertIn('low, medium, high', row['runtime_error'])
        self.assertFalse(row['bootstrap_sent'])
        self.assertNotIn('session/prompt', [e['method'] for e in self.read_events()])

    def test_uncertain_prompt_is_quarantined_until_reconciled(self):
        actor = self.create(); wid = actor['worker_id']
        p = self.start_runner(actor, TEST_CRASH='1'); p.wait(timeout=20)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.store.agent(wid)['deepseek_turn_state'], 'uncertain')
        self.assertIn('uncertain', self.create(fail=True))
        with mock.patch('hordebash.tmux.alive', return_value=False):
            self.invoke(['resolve-deepseek-turn', '--worker-id', wid, '--delivered'])
        self.assertTrue(self.store.agent(wid)['bootstrap_sent'])

    def test_native_binding_is_actor_state_specific(self):
        actor = self.create(); wid = actor['worker_id']
        self.store.db.execute("UPDATE agents SET deepseek_initialized=1,deepseek_session_id='native',deepseek_binding_token='private-test-token' WHERE id=?", (wid,)); self.store.db.commit()
        bound = {'HORDEBASH_STATE': str(self.state), 'HORDEBASH_WORKER_ID': wid, 'HORDEBASH_RUN_ID': self.runid, 'HORDEBASH_DEEPSEEK_BINDING_TOKEN': 'private-test-token'}
        with mock.patch.dict(os.environ, bound):
            self.assertEqual(self.invoke(['bind-session', '--worker-id', wid])['state'], 'ready')
            with mock.patch.dict(os.environ, {'HORDEBASH_DEEPSEEK_BINDING_TOKEN': 'wrong'}):
                self.assertIn('bound Worker', self.invoke(['bind-session', '--worker-id', wid], fail=True))


if __name__ == '__main__':
    unittest.main()
