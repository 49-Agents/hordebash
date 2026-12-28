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
from hordebash.deepseek_runner import ACP
from hordebash.store import Store

ROOT = Path(__file__).resolve().parents[1]
try:
    from . import fakeclients
except ImportError:
    import fakeclients
FAKE = r'''
import json,os,subprocess,sys
sid='native-session-one'
def options():
 return [{'id':'model','currentValue':json.dumps(['deepseek-official','example-deepseek-model'])},
         {'id':'reasoning_effort','currentValue':'max','options':[{'value':'max'}]}]
def helper(*args):
 r=subprocess.run([sys.executable,os.environ['TEST_HELPER'],'--state',os.environ['HORDEBASH_STATE'],*args],capture_output=True,text=True)
 if r.returncode: raise RuntimeError('helper rejected native identity')
 return json.loads(r.stdout)
for line in sys.stdin:
 f=json.loads(line)
 if 'method' not in f: continue
 m=f['method'];p=f.get('params',{});result={}
 with open(os.environ['TEST_EVENTS'],'a') as out:out.write(json.dumps({'method':m,'sessionId':p.get('sessionId'),'bootstrap':'From the user (via the review workflow):' in str(p),'tiny_policy':'Inspect the diff only for tiny edits.' in str(p)})+'\n')
 if m=='initialize':result={'protocolVersion':1,'agentCapabilities':{'sessionCapabilities':{'resume':{},'close':{}}}}
 elif m in ('session/new','session/resume'):result={'sessionId':sid,'configOptions':options()}
 elif m=='session/set_config_option':result={'configOptions':options()}
 elif m=='session/prompt':
  if os.environ.get('TEST_CRASH'):sys.exit(9)
  assert 'CODEX_THREAD_ID' not in os.environ
  helper('bind-session','--worker-id',os.environ['HORDEBASH_WORKER_ID'])
  inbox=helper('inbox','next')
  if inbox['messages']:
   for msg in inbox['messages']:
    if not msg['body'].startswith('ASTRA_APPROVED'):
     helper('send-reply','--worker-id',os.environ['HORDEBASH_WORKER_ID'],'--body','revision done','--reply-to',str(msg['id']),'--idempotency-key','reply-'+str(msg['id']))
    else:helper('inbox','acknowledge','--token',inbox['token'],'--message-id',str(msg['id']))
  else:helper('send-reply','--worker-id',os.environ['HORDEBASH_WORKER_ID'],'--body','implementation done','--idempotency-key','initial-done')
  result={'stopReason':'end_turn'}
 print(json.dumps({'jsonrpc':'2.0','id':f['id'],'result':result}),flush=True)
'''


class DeepSeekTests(unittest.TestCase):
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
        self.manager = '11111111-1111-4111-8111-111111111111'
        self.runid = '22222222-2222-4222-8222-222222222222'
        self.env = {'CODEX_THREAD_ID': self.manager, 'CODEX_HOME': str(self.root / 'codex'),
                    'TEST_HELPER': str(ROOT / 'hordebash_cli.py'), 'TEST_EVENTS': str(self.events)}
        self.environment = mock.patch.dict(os.environ, self.env)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.check = shlex.join([sys.executable, '-c', 'pass'])
        self.command = shlex.join([sys.executable, str(self.fake)])
        self.defaults = {'executor_backend': 'claude-code', 'claude_model': 'claude-sonnet-5-6',
                         'claude_effort': 'xhigh', 'review_loop': False,
                         'deepseek_model': 'example-deepseek-model', 'deepseek_command': self.command, 'deepseek_check_command': self.check}
        (self.root / 'local.json').write_text(json.dumps({'defaults': self.defaults, 'models': {
            'example-deepseek-model': {'reasoning_effort_supported': False, 'reasoning_effort': 'none'}}}))
        self.args = ['run-start', '--run-id', self.runid, '--goal', 'test', '--workspace', str(self.root),
                     '--worker-name', 'deep-test', '--handoff-file', str(self.handoff)]
        self.store = Store(self.state)
        self.addCleanup(self.store.close)

    def invoke(self, args, fail=False):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            if fail:
                with self.assertRaises(SystemExit):
                    cli.main(['--state', str(self.state), *args])
                return err.getvalue()
            self.assertEqual(cli.main(['--state', str(self.state), *args]), 0)
            return json.loads(out.getvalue())

    def create(self, extra=()):
        with mock.patch('hordebash.cli.launch', return_value=True), mock.patch('hordebash.cli.start_watcher', return_value={}), mock.patch('hordebash.cli.alive', return_value=False):
            return self.invoke([*self.args, '--executor-backend', 'deepseek', *extra])

    def wait(self, predicate, seconds=10):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            if predicate():
                return
            time.sleep(.05)
        self.fail('Timed out waiting for the synthetic runner')

    def start_runner(self, actor, **env):
        p = subprocess.Popen([sys.executable, str(ROOT / 'hordebash_cli.py'), '--state', str(self.state),
                              '_deepseek-run', '--worker-id', actor['worker_id']],
                             env={**os.environ, **env}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        def cleanup():
            if p.poll() is None:
                p.terminate()
                try:p.wait(timeout=15)
                except subprocess.TimeoutExpired:p.kill();p.wait()
        self.addCleanup(cleanup)
        return p

    def test_explicit_backend_preserves_defaults_and_ignores_legacy_codex_mapping(self):
        deep = self.create()
        self.assertEqual(deep['executor_backend'], 'deepseek')
        self.assertEqual(deep['worker_launch_effort'], 'max')
        self.assertFalse(deep['reviewLoop'])
        self.assertFalse(deep['idle_nudge_supported'])
        with mock.patch('hordebash.cli.launch', return_value=True), mock.patch('hordebash.cli.start_watcher', return_value={}), mock.patch('hordebash.cli.alive', return_value=False), mock.patch('hordebash.cli.shutil.which', side_effect=lambda x: '/bin/' + Path(x).name):
            args = self.args.copy();args[args.index('deep-test')] = 'default-test'
            normal = self.invoke(args)
        self.assertEqual(normal['executor_backend'], 'claude-code')
        self.assertEqual(normal['worker_model'], 'claude-sonnet-5-6')
        self.assertEqual(normal['worker_launch_effort'], 'xhigh')
        self.assertNotEqual(deep['worker_id'], normal['worker_id'])

    def test_nonmax_reviews_and_readiness_rejected_before_actor_creation(self):
        for flags, expected in [(['--worker-effort','high'],'max effort only'), (['--reviewLoop','true'],'reviewLoop false')]:
            error = self.invoke([*self.args,'--executor-backend','deepseek',*flags], fail=True)
            self.assertIn(expected,error)
        with mock.patch('hordebash.deepseek_runner.check_ready', side_effect=RuntimeError('upstream_model_missing')):
            self.assertIn('upstream_model_missing',self.invoke([*self.args,'--executor-backend','deepseek'],fail=True))
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM agents').fetchone()[0],0)

    def test_native_binding_is_actor_state_and_generation_specific(self):
        actor = self.create();wid=actor['worker_id']
        self.store.db.execute("UPDATE agents SET deepseek_initialized=1,deepseek_session_id='native',deepseek_binding_token='private-test-token' WHERE id=?",(wid,));self.store.db.commit()
        bound={'HORDEBASH_STATE':str(self.state),'HORDEBASH_WORKER_ID':wid,'HORDEBASH_RUN_ID':self.runid,'HORDEBASH_DEEPSEEK_BINDING_TOKEN':'private-test-token'}
        with mock.patch.dict(os.environ,bound):
            self.assertEqual(self.invoke(['bind-session','--worker-id',wid])['state'],'ready')
            question=self.invoke(['ask-question','--worker-id',wid,'--body','need a decision','--idempotency-key','question'])
            self.assertTrue(question['body'].startswith('WORKER_QUESTION'))
            with mock.patch.dict(os.environ,{'HORDEBASH_DEEPSEEK_BINDING_TOKEN':'wrong'}):
                self.assertIn('bound Worker',self.invoke(['bind-session','--worker-id',wid],fail=True))
            with mock.patch.dict(os.environ,{'HORDEBASH_STATE':'/wrong/state'}):
                self.assertIn('bound Worker',self.invoke(['inbox','next'],fail=True))
        with mock.patch.dict(os.environ, {'DSH_HORDEBASH_CONTEXT': json.dumps(bound)}):
            self.assertEqual(self.invoke(['bind-session','--worker-id',wid])['state'],'ready')
        self.assertNotIn('private-test-token',json.dumps(self.store.status(self.runid)))


    def test_persistent_runner_inbox_resume_and_approval(self):
        self.defaults['worker_extra_instructions'] = 'Inspect the diff only for tiny edits.'
        (self.root / 'local.json').write_text(json.dumps({'defaults': self.defaults}))
        actor=self.create();wid=actor['worker_id'];tid=actor['thread_id']
        p=self.start_runner(actor)
        self.wait(lambda:len(self.store.messages(tid))==1 and self.store.agent(wid)['bootstrap_sent'])
        before=len(self.events.read_text().splitlines());time.sleep(2.2)
        self.assertEqual(len(self.events.read_text().splitlines()),before,'Idle runner called the model')
        sid=self.store.agent(wid)['deepseek_session_id']
        p.terminate();p.wait(timeout=15)
        self.assertIsNone(self.store.agent(wid)['deepseek_binding_token'])
        self.store.send(tid,actor['manager_id'],'revise fixture','revision')
        resumed=self.start_runner(actor)
        self.wait(lambda:len(self.store.messages(tid))==3)
        self.assertEqual(self.store.agent(wid)['deepseek_session_id'],sid)
        self.store.approve(tid,actor['manager_id'],'review passed','approve')
        resumed.wait(timeout=15);self.assertEqual(resumed.returncode,0)
        events=[json.loads(x) for x in self.events.read_text().splitlines()]
        prompts=[x for x in events if x['method']=='session/prompt']
        self.assertEqual(sum(x['bootstrap'] for x in prompts),1)
        self.assertEqual(len(prompts),3)
        self.assertTrue(all(x['tiny_policy'] for x in prompts))
        self.assertTrue(any(x['method']=='session/resume' and x['sessionId']==sid for x in events))
        self.assertEqual(len(self.store.messages(tid)),4,'Approval created an acknowledgement loop')

    def test_uncertain_prompt_is_quarantined_until_manager_reconciles(self):
        actor=self.create();wid=actor['worker_id']
        p=self.start_runner(actor,TEST_CRASH='1');p.wait(timeout=15)
        self.assertNotEqual(p.returncode,0)
        self.assertEqual(self.store.agent(wid)['deepseek_turn_state'],'uncertain')
        self.assertIn('uncertain',self.invoke([*self.args,'--executor-backend','deepseek'],fail=True))
        with mock.patch('hordebash.tmux.alive',return_value=False):
            self.invoke(['resolve-deepseek-turn','--worker-id',wid,'--delivered'])
        self.assertTrue(self.store.agent(wid)['bootstrap_sent'])
        self.assertIsNone(self.store.agent(wid)['deepseek_turn_state'])

    def test_acp_malformed_response_and_identity_mismatch(self):
        env={**os.environ,'TEST_EVENTS':str(self.events)}
        with (self.root/'log').open('w') as log:
            rpc=ACP(self.command,str(self.root),env,log)
            try:
                with self.assertRaisesRegex(RuntimeError,'unexpected native session'):
                    rpc.open_session(str(self.root),'example-deepseek-model','wrong-native-id')
            finally:rpc.close()
        bad=self.root/'bad.py';bad.write_text("import sys\nfor line in sys.stdin: print('bad json',flush=True)\n")
        with (self.root/'log').open('w') as log:
            rpc=ACP(shlex.join([sys.executable,str(bad)]),str(self.root),env,log)
            try:
                with self.assertRaisesRegex(RuntimeError,'Malformed'):
                    rpc.request('initialize',{})
            finally:rpc.close()


if __name__=='__main__':unittest.main()
