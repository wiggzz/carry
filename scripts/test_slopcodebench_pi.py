"""Model-free tests of Pi and SCB's invocation/grade boundary."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
import uuid

from scripts import slopcodebench_pi as pi
from scripts import slopcodebench_runtime as runtime
from scripts import benchmark_comparison as comparison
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

    def test_passing_grade_cannot_hide_failed_pi_invocation(self):
        # Replace Docker/official runner I/O, not Carry's record production or
        # paid-comparison aggregation. The runner writes a grade even when its
        # inference result reports an exit-zero terminal Pi error.
        ident = str(uuid.uuid4())
        policy = NS(value='any', check=lambda passed, total: passed == total)
        report = NS(infrastructure_failure=False, pytest_collected=1, tests=[NS(status='passed')],
                    pass_counts={'Core': 1}, total_counts={'Core': 1})
        checkpoints = ['checkpoint_1', 'checkpoint_2']
        def run_slot(destination, fail):
            def run_official(_, mark_checkpoint, output, _progress):
                for i, name in enumerate(checkpoints):
                    mark_checkpoint()['pi_session_id'] = ident
                    directory = output / name
                    directory.mkdir()
                    events = [{'type': 'session', 'id': ident}, {'type': 'agent_end', 'messages': [
                        {'role': 'assistant', 'stopReason': 'error' if fail and i == 1 else 'stop'}]}]
                    # Actual Pi terminal decoder, as used after a zero exit.
                    try:
                        pi.terminal_turn('\n'.join(map(json.dumps, events)))
                    except ValueError:
                        had_error = True
                    else:
                        had_error = False
                    (directory / 'inference_result.json').write_text(json.dumps({'had_error': had_error}))
                    (directory / 'evaluation.json').write_text('{}')
                return NS(run=lambda: None)
            def load_grade(directory):
                self.assertTrue((directory / 'evaluation.json').is_file())
                return report
            official = NS(evaluate_agent_snapshot=None, AgentRunner=run_official)
            modules = {
                'slop_code.agent_runner': NS(runner=official),
                'slop_code.agent_runner.agents.codex.agent': NS(CodexAgent=object, CodexModelProvider=None),
                'slop_code.agent_runner.credentials': NS(ProviderCredential=None, CredentialType=None),
                'slop_code.agent_runner.models': NS(AgentCostLimits=None, AgentRunSpec=NS),
                'slop_code.evaluation': NS(CorrectnessResults=NS(from_dir=load_grade), PassPolicy=lambda _: policy),
            }
            def start_network(*, state_dir, **kwargs):
                state_dir.mkdir()
                (state_dir / 'benchmark-events.jsonl').touch()
                return {'state_dir': state_dir}
            arm = 'compact' if fail else 'direct'
            slot = dict(namespace=arm, proxy_mode=arm if fail else 'disabled', name=arm,
                        task_id='synthetic', checkpoints=checkpoints, repetition=1)
            with patch.dict(sys.modules, modules), \
                    patch.object(runtime, 'official_components', return_value=(NS(name='synthetic'), None, policy)), \
                    patch.object(runtime, 'protected_runtimes', return_value=nullcontext(destination.parent)), \
                    patch.object(runtime.pi, 'make_agent', side_effect=lambda *, mark_checkpoint, **_: mark_checkpoint), \
                    patch.object(runtime.swebench_smoke, 'start_agent_network', side_effect=start_network), \
                    patch.object(runtime.swebench_smoke, 'cleanup_agent_network'), \
                    patch.object(runtime.proxy_benchmark, 'capture_evidence', return_value={'ledger_complete': True}):
                return slot, runtime.run_slot(contract, slot, prepared, destination)

        contract = {'settings': dict(harness='pi', session_mode='continuous', model='gpt-6-luna', pi_version=pi.PI_VERSION)}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            prompt = root / 'prompt'
            prompt.touch()
            prepared = dict(prompt=str(prompt), source_root=str(root), gateway_image='fixture',
                            carry_image='fixture', agent_image='fixture')
            slots, rows = zip(run_slot(root / 'direct', False), run_slot(root / 'compact', True))
            self.assertEqual([r['status'] for r in rows[0]], ['evaluated', 'evaluated'])
            self.assertEqual([r['pi_session_id'] for r in rows[1]], [ident, ident])
            first, failed = rows[1]
            self.assertEqual(first['status'], 'evaluated')
            self.assertEqual(failed['status'], 'agent-failed')
            self.assertIs(failed['resolved'], False)
            self.assertIs(failed['official_resolved'], True)
            plan = dict(slots=slots, expected_records=4, contract_sha256=failed['contract_sha256'],
                        benchmark='slopcodebench', evidence_kind='synthetic-fixture',
                        arms=[{'name': 'direct'}, {'name': 'compact'}])
            result = comparison.summarize(plan, [*rows[0], *rows[1]])
            self.assertEqual(result['arms']['compact']['denominator'], 2)
            self.assertEqual(result['arms']['compact']['unknown_scores'], 0)
            self.assertEqual(result['arms']['compact']['failed_pi_invocations'], 1)
            self.assertFalse(result['comparison_valid'])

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
