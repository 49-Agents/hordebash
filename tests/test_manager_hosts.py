from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hordebash import cli, hosts
from hordebash.store import Store

CLAUDE_SESSION = "52345678-1234-5678-1234-567812345678"
OTHER_SESSION = "62345678-1234-5678-1234-567812345678"
CODEX_THREAD = "12345678-1234-5678-1234-567812345678"
RUN_ID = "42345678-1234-5678-1234-567812345678"


def which_without_codex(name):
    return None if name.rsplit('/', 1)[-1] == 'codex' else '/usr/bin/' + name.rsplit('/', 1)[-1]


class HostDetection(unittest.TestCase):
    def detect(self, **env):
        clean = {k: v for k, v in os.environ.items() if k not in ('CODEX_THREAD_ID', 'CLAUDE_CODE_SESSION_ID', 'HORDEBASH_MANAGER_PROVIDER')}
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True):
            return hosts.manager_host(required=False)

    def test_each_provider_is_detected_from_its_own_environment(self):
        self.assertEqual(self.detect(CODEX_THREAD_ID=CODEX_THREAD).provider, 'codex')
        found = self.detect(CLAUDE_CODE_SESSION_ID=CLAUDE_SESSION)
        self.assertEqual((found.provider, found.session_id), ('claude-code', CLAUDE_SESSION))

    def test_codex_wins_when_both_are_present_and_override_selects_claude(self):
        both = dict(CODEX_THREAD_ID=CODEX_THREAD, CLAUDE_CODE_SESSION_ID=CLAUDE_SESSION)
        self.assertEqual(self.detect(**both).provider, 'codex')
        self.assertEqual(self.detect(**both, HORDEBASH_MANAGER_PROVIDER='claude-code').session_id, CLAUDE_SESSION)

    def test_nothing_detected_is_a_clear_error(self):
        self.assertIsNone(self.detect())
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(ValueError, 'No Manager session found'):
            hosts.manager_host()

    def test_claude_home_follows_config_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            found = self.detect(CLAUDE_CODE_SESSION_ID=CLAUDE_SESSION, CLAUDE_CONFIG_DIR=tmp)
            self.assertEqual(found.home, str(Path(tmp).resolve()))


class ClaudeManagerWorkflow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.state = root / "private" / "state.sqlite3"
        self.state.parent.mkdir(parents=True)
        self.workspace = root / "actor"
        self.workspace.mkdir()
        self.handoff = root / "handoff.md"
        self.handoff.write_text("Implement the parser.")
        self.claude_home = root / "claude-config"
        self.claude_home.mkdir()
        clean = {k: v for k, v in os.environ.items() if k not in ('CODEX_THREAD_ID', 'CLAUDE_CODE_SESSION_ID', 'HORDEBASH_MANAGER_PROVIDER')}
        patcher = mock.patch.dict(os.environ, {**clean, 'CLAUDE_CODE_SESSION_ID': CLAUDE_SESSION,
                                               'CLAUDE_CONFIG_DIR': str(self.claude_home),
                                               'CODEX_HOME': str(root / "codex-home")}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        for target, kwargs in (("hordebash.cli.launch", {"return_value": True}), ("hordebash.cli.start_watcher", {"return_value": {"session": "w"}}),
                               ("hordebash.cli.alive", {"return_value": False}), ("hordebash.cli.shutil.which", {"side_effect": which_without_codex})):
            started = mock.patch(target, **kwargs)
            started.start()
            self.addCleanup(started.stop)

    def invoke(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--state", str(self.state), *map(str, argv)])
        self.assertEqual(code, 0)
        try:
            return json.loads(out.getvalue())
        except ValueError:
            return out.getvalue()

    def fails(self, *argv, contains):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            cli.main(["--state", str(self.state), *map(str, argv)])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn(contains, err.getvalue())

    def start(self, **extra):
        return self.invoke("run-start", "--run-id", RUN_ID, "--goal", "Parse", "--workspace", self.workspace,
                           "--worker-name", "parser", "--handoff-file", self.handoff, "--executor-backend", "claude-code")

    def as_session(self, session):
        return mock.patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': session})

    def test_run_start_binds_a_claude_manager_without_a_codex_cli(self):
        result = self.start()
        self.assertEqual(result['manager_provider'], 'claude-code')
        self.assertEqual(result['manager_wakeup']['mode'], 'background-wait')
        self.assertIn(' wait', result['manager_wakeup']['command'])
        store = Store(self.state)
        self.addCleanup(store.close)
        manager = store.agent(result['astra_id'])
        self.assertEqual((manager['host_provider'], manager['host_session_id'], manager['host_home']),
                         ('claude-code', CLAUDE_SESSION, str(self.claude_home.resolve())))
        self.assertIsNone(manager['codex_thread_id'])
        self.assertEqual(self.start()['astra_id'], result['astra_id'])

    def test_a_run_cannot_be_taken_over_by_another_session_or_host(self):
        self.start()
        with self.as_session(OTHER_SESSION):
            self.fails("run-start", "--run-id", RUN_ID, "--goal", "Parse", "--workspace", self.workspace,
                       "--worker-name", "parser", "--handoff-file", self.handoff, "--executor-backend", "claude-code",
                       contains="different host_session_id")

    def test_only_the_bound_claude_manager_can_send_and_approve(self):
        actor = self.start()
        store = Store(self.state)
        self.addCleanup(store.close)
        body = Path(self.tmp.name) / "review.md"
        body.write_text("MANAGER_REVIEW 1. rename it")
        sent = self.invoke("send", "--thread-id", actor['thread_id'], "--body-file", body, "--idempotency-key", "k1")
        self.assertTrue(sent)
        with self.as_session(OTHER_SESSION):
            self.fails("send", "--thread-id", actor['thread_id'], "--body-file", body, "--idempotency-key", "k2",
                       contains="not the Manager bound")
        self.invoke("approve", "--thread-id", actor['thread_id'], "--body-file", body, "--idempotency-key", "k3")

    def test_manager_inbox_is_read_through_its_claude_session(self):
        actor = self.start()
        store = Store(self.state)
        self.addCleanup(store.close)
        store.send(actor['thread_id'], actor['luna_id'], 'WORKER_QUESTION\nWhich name?', 'q1')
        claimed = self.invoke("inbox", "next")
        self.assertEqual(len(claimed['messages']), 1)
        self.assertIn('Which name?', claimed['messages'][0]['body'])
        with self.as_session(OTHER_SESSION):
            self.fails("inbox", "next", contains="not a bound Hordebash recipient")

    def test_wait_prints_the_wakeup_once_and_times_out_otherwise(self):
        actor = self.start()
        store = Store(self.state)
        self.addCleanup(store.close)
        with self.assertRaises(SystemExit) as quiet, contextlib.redirect_stdout(io.StringIO()):
            cli.main(["--state", str(self.state), "wait", "--timeout", "0"])
        self.assertEqual(quiet.exception.code, 3)
        store.send(actor['thread_id'], actor['luna_id'], 'finished: done', 'r1')
        text = self.invoke("wait", "--timeout", "5")
        self.assertIn('inbox next', text)
        self.assertIn('acknowledge', text)
        state = store.db.execute("SELECT state FROM inbox_notifications WHERE recipient_id=?", (actor['astra_id'],)).fetchone()[0]
        self.assertEqual(state, 'sent')
        with self.assertRaises(SystemExit) as again, contextlib.redirect_stdout(io.StringIO()):
            cli.main(["--state", str(self.state), "wait", "--timeout", "0"])
        self.assertEqual(again.exception.code, 3)

    def test_the_codex_watcher_never_delivers_to_a_claude_manager(self):
        actor = self.start()
        store = Store(self.state)
        self.addCleanup(store.close)
        store.send(actor['thread_id'], actor['luna_id'], 'finished: done', 'r1')
        with mock.patch('hordebash.cli.queue_message') as queue:
            result = self.invoke("poll")
        queue.assert_not_called()
        self.assertEqual(result['delivered'], [])

    def test_wait_is_refused_for_a_codex_manager_and_for_a_worker(self):
        with mock.patch.dict(os.environ, {'CODEX_THREAD_ID': CODEX_THREAD, 'CODEX_HOME': str(Path(self.tmp.name) / 'codex-home')}), \
                mock.patch('hordebash.cli.shutil.which', side_effect=lambda x: '/usr/bin/' + x):
            self.invoke("run-start", "--run-id", RUN_ID, "--goal", "Parse", "--workspace", self.workspace,
                        "--worker-name", "parser", "--handoff-file", self.handoff, "--executor-backend", "claude-code")
            self.fails("wait", "--timeout", "0", contains="pushed wake-ups")
        # A run bound to a Codex Manager cannot be re-bound by a Claude session.
        self.fails("run-start", "--run-id", RUN_ID, "--goal", "Parse", "--workspace", self.workspace,
                   "--worker-name", "parser", "--handoff-file", self.handoff, "--executor-backend", "claude-code",
                   contains="already has a different")


if __name__ == '__main__':
    unittest.main()
