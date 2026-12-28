import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from hordebash.runtime_status import deepseek_status, summarize_events


class RuntimeStatusTests(unittest.TestCase):
    def lines(self, *events):
        return [json.dumps({'type': kind, 'time': i, 'data': data}) + '\n'
                for i, (kind, data) in enumerate(events)]

    def test_rate_limit_is_distinct_from_running_and_resets_per_turn(self):
        events = self.lines(('turn/start', {}), ('llm/retry', {
            'failure': {'status': 429, 'message': 'private provider content'}, 'delayMs': 5000}))
        waiting = summarize_events(events)
        self.assertEqual(waiting['observed_activity'], 'waiting_for_capacity')
        self.assertEqual(waiting['turn_rate_limit_retries'], 1)
        self.assertEqual(waiting['turn_retry_backoff_seconds'], 5)
        self.assertNotIn('private', json.dumps(waiting))
        running = summarize_events(events + self.lines(('assistant/message', {})))
        self.assertEqual(running['observed_activity'], 'running')
        resumed = summarize_events(events + self.lines(('turn/end', {'reason': {'kind': 'completed'}}), ('turn/start', {})))
        self.assertEqual(resumed['rate_limit_retries'], 1)
        self.assertEqual(resumed['turn_rate_limit_retries'], 0)

    def test_incomplete_line_and_oversized_scan(self):
        result = summarize_events(self.lines(('turn/start', {})) + ['{"type":'])
        self.assertTrue(result['available'])
        self.assertFalse(summarize_events(['x' * (2 * 1024 * 1024 + 1)])['available'])

    @unittest.skipUnless(shutil.which('zstd'), 'zstd unavailable')
    def test_exact_compressed_session_is_read_without_changing_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / 'launcher.json'
            config.write_text(json.dumps({'dsh_home': tmp}))
            path = root / 'sessions' / 'workspace' / 'saved-id' / 'session.v3.jsonl.zstd'
            path.parent.mkdir(parents=True)
            events = ''.join(self.lines(('turn/start', {}), ('llm/retry', {'failure': {'code': 'RATE_LIMIT'}, 'delayMs': 2000})))
            data = subprocess.check_output(['zstd', '-q', '-c'], input=events.encode())
            path.write_bytes(data)
            with mock.patch.dict(os.environ, {'DEEP_LAUNCHER_CONFIG': str(config)}):
                result = deepseek_status('saved-id')
                self.assertTrue(result['snapshot_complete'])
                self.assertEqual(result['rate_limit_retries'], 1)
                self.assertFalse(deepseek_status('other-id')['available'])
            self.assertEqual(path.read_bytes(), data)
