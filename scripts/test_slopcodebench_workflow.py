"""Execute the manual workflow's actual credential-free shell gates.

These are local shell/process tests, not GitHub Actions or Docker qualification.
"""
import copy
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
import shutil
from unittest.mock import patch

import yaml
from scripts import benchmark_comparison as comparison
from scripts import slopcodebench as scb
from scripts.test_benchmark_comparison import contract
from scripts.test_swebench_comparison import events

SOURCE = Path(__file__).resolve().parents[1]
WORKFLOW = SOURCE/'.github/workflows/run-slopcodebench.yml'


class WorkflowShellTests(unittest.TestCase):
    def workflow(self):
        return yaml.safe_load(WORKFLOW.read_text())

    def steps(self):
        return [step for job in self.workflow()['jobs'].values() for step in job['steps']]

    def shell(self, name, env, *, cwd=SOURCE):
        step = next(step for step in self.steps() if step.get('name') == name)
        return subprocess.run(['/bin/bash', '-euo', 'pipefail', '-c', step['run']],
            cwd=cwd, env={**os.environ, 'SCB_PYTHON': sys.executable, **env},
            capture_output=True, text=True, timeout=10)

    @unittest.skipUnless(os.environ.get('SCB_CARRY_BINARY'), 'exact built Carry binary required')
    def test_build_probe_needs_no_credentials_and_creates_no_agent_session(self):
        with tempfile.TemporaryDirectory(prefix='scb build probe ') as directory:
            root = Path(directory)
            binary = root/'target/x86_64-unknown-linux-musl/release/carry'
            binary.parent.mkdir(parents=True)
            shutil.copyfile(os.environ['SCB_CARRY_BINARY'], binary)
            binary.chmod(0o555)
            tools = root/'bin'; tools.mkdir()
            for name in ('rustup', 'sudo', 'cargo'):
                tool = tools/name
                tool.write_text('#!/bin/sh\nexit 0\n')
                tool.chmod(0o755)
            home = root/'home'; home.mkdir()
            with patch.dict(os.environ, {'PATH': str(tools)+':'+os.defpath,
                                         'HOME': str(home), 'TMPDIR': str(root)}, clear=True):
                result = self.shell('Build this exact source portable Carry (no secrets)', {}, cwd=root)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list(home.iterdir()), [], 'build probe initialized agent state')

    def test_output_initializer_preserves_spaced_runner_path(self):
        with tempfile.TemporaryDirectory(prefix='scb output ') as directory:
            root = Path(directory)
            env_file = root/'github-env'
            output = str(root/'official-scb')
            result = self.shell('Initialize hosted output directory',
                                {'SCB_OUTPUT': output, 'GITHUB_ENV': str(env_file)})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(env_file.read_text(), 'SCB_OUTPUT='+output+'\n')

    def test_budget_gate_rejects_nonfinite_unsafe_and_out_of_scope_values(self):
        for value, accepted in [('10', True), ('0.1', True), ('20', True), ('21', False),
                                ('0', False), ('-1', False), ('nan', False), ('inf', False),
                                ('10\nINJECT=1', False), ('$(exit 0)', False)]:
            with self.subTest(value=value):
                result = self.shell('Validate requested stop threshold (no secrets)', {'BUDGET_USD': value})
                self.assertEqual(result.returncode == 0, accepted, result.stderr)
        for shards, accepted in [('1', True), ('18', True), ('36', True), ('0', False),
                                 ('37', False), ('abc', False), ('1\nINJECT=1', False)]:
            with self.subTest(max_shards=shards):
                result = self.shell('Validate requested stop threshold (no secrets)',
                                    {'BUDGET_USD': '10', 'MAX_SHARDS': shards})
                self.assertEqual(result.returncode == 0, accepted, result.stderr)

    def test_shard_matrix_and_merge_shell_steps_preserve_fixed_denominator(self):
        config = contract('slopcodebench')
        config.update(runner_commit='af5a9cbc311605b5cceb80200ca9832bdff2d7b1',
                      dataset_commit='9cd9ca3a51c3d3e2a99d2488a25baf73a2204451',
                      repetitions=2)
        config['selection'] = [{'id': 'cfgpipe', 'checkpoints': ['checkpoint_'+str(i) for i in range(1, 7)]}]
        run_plan = scb.plan(config)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); (root/'prepared').mkdir()
            (root/'prepared/contract.json').write_text(json.dumps(config))
            gh_out = root/'github-output'
            res = self.shell('Compute deterministic shard matrix (no secrets)',
                             {'SCB_OUTPUT': str(root), 'BUDGET_USD': '10', 'MAX_SHARDS': '18',
                              'GITHUB_OUTPUT': str(gh_out)})
            self.assertEqual(res.returncode, 0, res.stderr)
            outputs = dict(line.split('=', 1) for line in gh_out.read_text().splitlines())
            self.assertEqual(outputs['shard_count'], '2')
            self.assertEqual(float(outputs['per_shard_budget_usd']), 5.0)
            matrix = json.loads(outputs['matrix'])
            self.assertEqual([item['index'] for item in matrix['include']], [0, 1])

            for idx in (0, 1):
                shard_plan = comparison.partition_plan(run_plan, idx, 2)
                shard_dir = root/f'shards/official-scb-shard-1-1-{idx}/shard'
                shard_dir.mkdir(parents=True)
                (shard_dir/'contract.json').write_text(json.dumps(config))
                (shard_dir/'plan.json').write_text(json.dumps(shard_plan))
                rows = [{'namespace': slot['namespace'], 'contract_sha256': run_plan['contract_sha256'],
                         'checkpoint': cp, 'task_id': slot['task_id'], 'arm': slot['name'],
                         'repetition': slot['repetition'], 'status': 'evaluated',
                         'resolved': False, 'quality': {},
                         'events': [{**event, 'request_id': f"{slot['name']}-{slot['repetition']}-{cp}"}
                                    for event in events()]}
                        for slot in shard_plan['slots'] for cp in slot['checkpoints']]
                (shard_dir/'records.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows))

            merge_res = self.shell('Merge shard outcomes with exact-denominator validation (no secrets)',
                                   {'SCB_OUTPUT': str(root), 'EXPECTED_SHARDS': '2'})
            self.assertEqual(merge_res.returncode, 0, merge_res.stderr)
            gate_res = self.shell('Reject incomplete or unpriced comparison (no secrets)', {'SCB_OUTPUT': str(root)})
            self.assertEqual(gate_res.returncode, 0, gate_res.stderr)

            # Missing one shard must fail closed.
            shutil.rmtree(root/'paired')
            shutil.rmtree(root/'shards/official-scb-shard-1-1-1')
            bad_merge = self.shell('Merge shard outcomes with exact-denominator validation (no secrets)',
                                   {'SCB_OUTPUT': str(root), 'EXPECTED_SHARDS': '2'})
            self.assertNotEqual(bad_merge.returncode, 0)

    def test_workflow_isolates_secrets_and_pins_all_actions(self):
        wf = self.workflow()
        jobs = wf['jobs']
        self.assertEqual(set(jobs), {'prepare', 'run-shard', 'merge'})
        self.assertNotIn('environment', jobs['prepare'])
        self.assertNotIn('environment', jobs['merge'])
        self.assertEqual(jobs['run-shard']['environment'], 'swe-bench')
        self.assertIs(jobs['run-shard']['strategy']['fail-fast'], False)
        for job_name in ('prepare', 'merge'):
            self.assertNotIn('secrets.', yaml.safe_dump(jobs[job_name]))
        for step in self.steps():
            if 'uses' in step:
                self.assertRegex(step['uses'], r'@[0-9a-f]{40}$', step['uses'])

    def test_terminal_gate_accepts_only_complete_priced_fixed_denominator(self):
        config = contract('slopcodebench')
        config.update(runner_commit='af5a9cbc311605b5cceb80200ca9832bdff2d7b1',
                      dataset_commit='9cd9ca3a51c3d3e2a99d2488a25baf73a2204451')
        config['selection'] = [{'id': 'cfgpipe', 'checkpoints': ['checkpoint_'+str(i) for i in range(1, 7)]}]
        run_plan = scb.plan(config)
        rows = [{'namespace': slot['namespace'], 'contract_sha256': run_plan['contract_sha256'],
                'checkpoint': cp, 'task_id': slot['task_id'], 'arm': slot['name'], 'status': 'evaluated',
                'resolved': False, 'quality': {},
                'events': [{**event, 'request_id': slot['name']+'-'+cp} for event in events()]}
                for slot in run_plan['slots'] for i, cp in enumerate(slot['checkpoints'])]
        variants = {'valid-unresolved': copy.deepcopy(rows), 'missing': copy.deepcopy(rows[:-1]),
                    'duplicate': copy.deepcopy(rows[:-1]+[rows[0]]), 'infra': copy.deepcopy(rows),
                    'unknown-price': copy.deepcopy(rows)}
        variants['infra'][0].update(status='infrastructure-error', resolved=None)
        variants['unknown-price'][0]['events'] = [{'ledger_capture_incomplete': True}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); (root/'paired').mkdir(); (root/'prepared').mkdir()
            (root/'paired/plan.json').write_text(json.dumps(run_plan))
            (root/'paired/contract.json').write_text(json.dumps(config))
            (root/'prepared/contract.json').write_text(json.dumps(config))
            for name, records in variants.items():
                with self.subTest(name=name):
                    (root/'paired/records.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in records))
                    result = self.shell('Reject incomplete or unpriced comparison (no secrets)', {'SCB_OUTPUT': str(root)})
                    self.assertEqual(result.returncode == 0, name == 'valid-unresolved', result.stderr)


if __name__ == '__main__':
    unittest.main()
