"""No-provider tests of the installed Pi CLI and SCB's exact resume contract."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import uuid

from scripts import slopcodebench_pi as pi
from scripts.proxy_native_fixture import Fixture


class PiSessionTest(unittest.TestCase):
    def test_resume_rejects_missing_wrong_and_symlinked_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / pi.SESSION_FILE
            ident = str(uuid.uuid4())
            with self.assertRaisesRegex(ValueError, 'original session'):
                pi.require_session(path, ident)
            path.write_text(json.dumps({'type': 'session', 'id': ident}) + '\n')
            pi.require_session(path, ident)
            with self.assertRaisesRegex(ValueError, 'original session'):
                pi.require_session(path, str(uuid.uuid4()))
            moved = path.with_suffix('.bak')
            path.rename(moved)
            path.symlink_to(moved)
            with self.assertRaisesRegex(ValueError, 'original session'):
                pi.require_session(path, ident)

    def test_ignores_settled_event_but_rejects_failed_terminal_response(self):
        header = {'type': 'session', 'id': str(uuid.uuid4())}
        end = {'type': 'agent_end', 'messages': [{'role': 'assistant', 'stopReason': 'error'}]}
        def transcript():
            return '\n'.join(map(json.dumps, [header, end, {'type': 'agent_settled'}]))
        with self.assertRaisesRegex(ValueError, 'final assistant turn'):
            pi.terminal_turn(transcript())
        end['messages'][0]['stopReason'] = 'stop'
        self.assertEqual(pi.terminal_turn(transcript()), header['id'])

    @unittest.skipUnless(os.environ.get('SCB_PI_BINARY'), 'requires pinned installed Pi')
    def test_real_responses_requests_keep_prompt_and_tool_result_on_reopen(self):
        binary = os.environ['SCB_PI_BINARY']
        model = 'gpt-6-luna'
        with tempfile.TemporaryDirectory() as dirpath, Fixture('pi') as provider:
            home = Path(dirpath) / 'home'
            work = Path(dirpath) / 'workspace'
            work.mkdir()
            pi.configure(home, provider.url + '/v1', model)
            env = {'HOME': str(home), 'PATH': os.environ['PATH'], 'OPENAI_API_KEY': 'scb-fixture-only'}
            self.assertEqual(subprocess.check_output([binary, '--version'], env=env, text=True,
                                                     timeout=15).strip(), pi.PI_VERSION)
            def run(prompt):
                result = subprocess.run(pi.command(binary, home=home, model=model, reasoning='medium',
                                                   prompt=prompt), cwd=work, env=env,
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                return pi.terminal_turn(result.stdout)
            first = run('SCB_FIRST_CHECKPOINT')
            pi.require_session(home / pi.SESSION_FILE, first)
            self.assertEqual((work / 'proxy-fixture.txt').read_text(), 'FIXTURE_TOOL_OK')
            self.assertEqual(first, run('SCB_SECOND_CHECKPOINT'))
            self.assertEqual(provider.errors, [])
            self.assertEqual(len(provider.calls), 3)
            before, _, resumed = provider.calls
            self.assertEqual(before['model'], model)
            self.assertEqual(before['reasoning']['effort'], 'medium')
            self.assertEqual(before['prompt_cache_key'], resumed['prompt_cache_key'])
            self.assertEqual(before['input'], resumed['input'][:len(before['input'])])
            self.assertTrue(all(item['type'] == 'function' for item in resumed['tools']))
            self.assertIn('SCB_SECOND_CHECKPOINT', json.dumps(resumed['input']))
            self.assertTrue(any(item.get('type') == 'function_call_output' and 'FIXTURE_TOOL_OK' in item['output']
                                for item in resumed['input']))
