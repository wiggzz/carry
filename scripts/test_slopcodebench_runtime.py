"""Real pinned SCB runner/evaluator and Docker isolation; owned fake native/provider.

Run ONLY in disposable hosted CI. All reported scores/usage are synthetic fixtures.
"""
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from scripts import slopcodebench as scb
from scripts import slopcodebench_fixture as fixture
from scripts import slopcodebench_runtime as runtime
from scripts import benchmark_comparison as comparison

SOURCE = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.environ.get('CARRY_SCB_HOSTED_FIXTURE') == '1', 'disposable hosted Docker fixture only')
class OfficialProtectedRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ['SCB_FIXTURE_OUTPUT'])
        cls.contract, cls.prepared, cls.provider = fixture.prepare(
            cls.root, Path(os.environ['SCB_UPSTREAM_ROOT']), Path(os.environ['SCB_CARRY_BINARY']))

    def test_actual_official_gold_and_paired_native_checkpoint_lifecycle(self):
        self.check_paired_native_checkpoint_lifecycle('official')

    def test_actual_continuous_variant_keeps_gateway_session_and_checkpoint_ledger(self):
        self.check_paired_native_checkpoint_lifecycle('continuous')

    def check_paired_native_checkpoint_lifecycle(self, mode):
        contract, prepared = copy.deepcopy(self.contract), self.prepared
        contract['settings']['session_mode'] = mode
        continuous = mode == 'continuous'
        paired = self.root/('paired' if not continuous else 'continuous-paired')
        runtime.preflight(contract, prepared, verify_sources=False, require_readiness=False)
        readiness = runtime.prepare_readiness(contract, prepared)
        self.assertEqual(readiness['model_requests'], 0)
        run_plan = runtime.preflight(contract, prepared, verify_sources=False)
        from scripts.benchmark_budget import SpendingAuthority
        # The separate SWE fixture continues the official SCB fixture's lease journal.
        budget_state = self.root/('synthetic-continuous-combined-budget.json' if continuous
                                  else 'synthetic-combined-budget.json')
        SpendingAuthority.create(budget_state, cap_usd='10', cloud_reserve_usd='0',
            cloud_bound={'evidence_kind': 'synthetic-fixture', 'rate_usd_per_hour': '0',
                         'maximum_seconds': 3600, 'cleanup_owner': 'owned-hosted-no-cloud-fixture'})
        frozen_copies = []
        publish = runtime.swebench_smoke.publish_agent_artifacts
        def publish_while_frozen(source, destination, **kwargs):
            if Path(destination).parent.name.startswith('scb-owned-snapshot-'):
                ids = subprocess.check_output(['docker', 'ps', '-q', '--filter', 'name=carry-scb-'], text=True).split()
                for identity in ids:
                    self.assertEqual(subprocess.check_output(
                        ['docker', 'inspect', '--format', '{{.State.Paused}}', identity], text=True).strip(), 'true')
                frozen_copies.append(ids)
            return publish(source, destination, **kwargs)
        with fixture.FixtureNetwork(self.provider) as network, \
             patch.dict(os.environ, {'BENCHMARK_BUDGET_STATE': str(budget_state)}), \
             patch.object(runtime.swebench_smoke, 'publish_agent_artifacts', side_effect=publish_while_frozen):
            report = comparison.dispatch(run_plan, contract, prepared, paired, runtime.run_slot, budget_usd=10.0)
        self.assertTrue(any(frozen_copies), 'no actual agent freeze was exercised')
        authority = json.loads(budget_state.read_text())
        self.assertIsNone(authority['active'])
        self.assertEqual([lease['identity'] for lease in authority['history']],
                         [slot['namespace'] for slot in run_plan['slots']])
        (self.root/('provider-synthetic-continuous.log' if continuous else 'provider-synthetic.log')).write_text(network.provider_log)
        rows = [json.loads(line) for line in (paired/'records.jsonl').read_text().splitlines()]
        self.assertEqual(len(rows), run_plan['expected_records'])
        self.assertTrue(report['comparison_valid'], json.dumps(rows, indent=2))
        self.assertTrue(report['cost_comparison_complete'], json.dumps(report, indent=2))
        self.assertEqual(report['evidence_kind'], 'synthetic-fixture')
        self.assertEqual(report['paired']['both_resolved'], 2)
        self.assertEqual(report['performance_qualifier'], 'rewrite-unproven')
        sessions = []
        for slot in run_plan['slots']:
            directory = paired/slot['namespace']
            official = directory/'official'
            final_snapshot = next((official/'checkpoint_2').rglob('synthetic-lifecycle.jsonl'))
            lifecycle = [json.loads(line) for line in final_snapshot.read_text().splitlines()]
            self.assertEqual([entry['checkpoint'] for entry in lifecycle], [1, 1, 2])
            self.assertEqual([entry['resume'] for entry in lifecycle], [False, True, continuous])
            self.assertEqual(lifecycle[0]['conversation'], lifecycle[1]['conversation'])
            self.assertEqual(lifecycle[1]['conversation'] == lifecycle[2]['conversation'], continuous)
            self.assertEqual(len({entry['pid'] for entry in lifecycle}), 3)
            self.assertEqual(len({entry['home'] for entry in lifecycle}), 1)
            sessions.append(lifecycle[0]['conversation'])
            arm = report['arms'][slot['name']]
            # Initial failed Codex invocation + official retry + next checkpoint.
            self.assertEqual(arm['native']['primary']['requests'], 3)
            self.assertEqual(arm['native']['primary']['completed_requests'], 3)
            self.assertGreater(arm['estimated_api_usd'], 0)
            arm_rows = [row for row in rows if row['namespace'] == slot['namespace']]
            self.assertTrue(all(row['quality'] for row in arm_rows))
            self.assertEqual([sum(e['event'] == 'completed' and e['actor'] == 'primary' for e in row['events'])
                              for row in arm_rows], [2, 1])
            if continuous:
                self.assertEqual([row['codex_thread_id'] for row in arm_rows], [sessions[-1]] * 2)
            gateway_log = (directory/'trusted-network'/'gateway-events.log').read_text()
            boundaries = [json.loads(line.split(' ', 1)[1])['session_id'] for line in gateway_log.splitlines()
                          if line.startswith('BENCHMARK_CONVERSATION ')]
            self.assertEqual(len(set(boundaries)), (1 if continuous else 2) if slot['name'] == 'compact' else 0)
        self.assertNotEqual(*sessions)
        leftovers = subprocess.check_output(['docker', 'ps', '-aq', '--filter', 'name=carry-scb-'], text=True)
        self.assertEqual(leftovers.strip(), '')
        leftover_volumes = subprocess.check_output(['docker', 'volume', 'ls', '-q', '--filter', 'name=carry-scb-'], text=True)
        self.assertEqual(leftover_volumes.strip(), '')
        networks = subprocess.check_output(['docker', 'network', 'ls', '--format', '{{.Name}}'], text=True).splitlines()
        self.assertFalse(any(name.startswith('carry-agent-') for name in networks))

    def test_actual_offline_native_application_requirements_setup(self):
        runtime.activate_upstream(self.prepared)
        from slop_code.execution import runtime as registry
        _, environment, _ = runtime.official_components(self.prepared, self.contract, 'synthetic_evolution')
        environment = environment.model_copy(update={
            'setup': environment.setup.model_copy(update={
                'eval_commands': ['uv init', 'uv add -r requirements.txt']})})
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            workspace = Path(directory)
            # deepdiff exists in the warmed pytest cache, NOT base Python.
            # This requires the application environment to be installed offline.
            (workspace/'requirements.txt').write_text('deepdiff\n')
            (workspace/'main.py').write_text('import deepdiff\nprint("offline-native-dependency-ready")\n')
            with runtime.protected_runtimes({}, self.prepared):
                baseline = registry.EXEC_RUNTIME_REGISTRY['docker'].spawn(environment,
                    working_dir=workspace, command="python -c 'import deepdiff'", is_evaluation=False,
                    static_assets={}, mounts={}, env_vars={}).execute(timeout=60)
                self.assertNotEqual(baseline.exit_code, 0)
                self.assertIn('ModuleNotFoundError', baseline.stderr)
                runner = registry.EXEC_RUNTIME_REGISTRY['docker'].spawn(environment,
                    working_dir=workspace, command='uv run main.py', is_evaluation=True,
                    static_assets={}, mounts={}, env_vars={})
                result = runner.execute(timeout=60)
            self.assertEqual(result.exit_code, 0, result.setup_stderr+'\n'+result.stderr)
            self.assertEqual(result.stdout.strip(), 'offline-native-dependency-ready')
            self.assertTrue((workspace/'uv.lock').is_file())
            self.assertTrue(result.setup_stdout or result.setup_stderr)

    def test_actual_offline_evaluator_handles_oversized_uv_cache_without_tmpfs_exhaustion(self):
        runtime.activate_upstream(self.prepared)
        from slop_code.execution import runtime as registry
        _, environment, _ = runtime.official_components(self.prepared, self.contract, 'synthetic_evolution')
        suffix = os.urandom(6).hex()
        base_tag = f'scb-oversized-base:{suffix}'
        oversized_tag = f'scb-oversized-cache:{suffix}'
        subprocess.run(['docker', 'tag', self.prepared['evaluator_image'], base_tag], check=True, capture_output=True, text=True)
        try:
            with tempfile.TemporaryDirectory(dir=self.root) as directory:
                root = Path(directory)
                context = root/'context'; context.mkdir()
                # Non-sparse 530 MiB payload exceeds the 512 MiB /tmp tmpfs cap.
                (context/'Dockerfile').write_text(
                    f'FROM {base_tag}\n'
                    'RUN python -c "f=open(\'/opt/scb-uv-cache/.oversized-cache-fixture\',\'wb\');'
                    'chunk=b\'x\'*(1024*1024);[f.write(chunk) for _ in range(530)];f.close()" '
                    '&& chmod a+rw /opt/scb-uv-cache/.oversized-cache-fixture\n'
                )
                subprocess.run(['docker', 'build', '--pull=false', '--tag', oversized_tag, str(context)],
                               check=True, capture_output=True, text=True, timeout=120)
                oversized_id = subprocess.check_output(
                    ['docker', 'image', 'inspect', '--format', '{{.Id}}', oversized_tag], text=True).strip()
                prepared_oversized = {**self.prepared, 'evaluator_image': oversized_id}
                env_oversized = environment.model_copy(update={
                    'docker': environment.docker.model_copy(update={'image': oversized_id}),
                    'setup': environment.setup.model_copy(update={
                        'eval_commands': ['uv init', 'uv add -r requirements.txt']})})
                for run_index in (1, 2):
                    workspace = root/f'workspace-{run_index}'; workspace.mkdir()
                    (workspace/'requirements.txt').write_text('deepdiff\n')
                    (workspace/'main.py').write_text(
                        'import os\n'
                        'from pathlib import Path\n'
                        'import deepdiff\n'
                        'assert os.environ["UV_CACHE_DIR"] == "/opt/scb-uv-cache"\n'
                        'assert not Path("/tmp/uv-cache").exists()\n'
                        'marker = Path("/opt/scb-uv-cache/.invocation-marker")\n'
                        'assert not marker.exists(), "previous invocation leaked into fresh cache volume"\n'
                        'marker.write_text("isolated")\n'
                        'print("oversized-cache-isolated-ok")\n'
                    )
                    with runtime.protected_runtimes({}, prepared_oversized):
                        result = registry.EXEC_RUNTIME_REGISTRY['docker'].spawn(env_oversized,
                            working_dir=workspace, command='uv run main.py', is_evaluation=True,
                            static_assets={}, mounts={}, env_vars={}).execute(timeout=120)
                    self.assertEqual(result.exit_code, 0, result.setup_stderr+'\n'+result.stderr)
                    self.assertEqual(result.stdout.strip(), 'oversized-cache-isolated-ok')
            leftover_containers = subprocess.check_output(
                ['docker', 'ps', '-aq', '--filter', 'name=carry-scb-'], text=True)
            self.assertEqual(leftover_containers.strip(), '')
            leftover_volumes = subprocess.check_output(
                ['docker', 'volume', 'ls', '-q', '--filter', 'name=carry-scb-'], text=True)
            self.assertEqual(leftover_volumes.strip(), '')
        finally:
            subprocess.run(['docker', 'rmi', '-f', oversized_tag, base_tag],
                           check=False, capture_output=True, text=True, timeout=60)

    def test_actual_sharded_image_transfer_execution_and_exact_merge(self):
        from scripts import slopcodebench_prepare as prepare_mod
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            root = Path(directory)
            # Prove docker save -> docker load preserves the exact immutable image ID.
            tarball = root/'prepared-image.tar'
            subprocess.run(['docker', 'save', '-o', str(tarball), self.prepared['agent_image']],
                           check=True, capture_output=True, text=True, timeout=120)
            subprocess.run(['docker', 'load', '-i', str(tarball)],
                           check=True, capture_output=True, text=True, timeout=120)
            loaded_id = subprocess.check_output(
                ['docker', 'image', 'inspect', '--format', '{{.Id}}', self.prepared['agent_image']],
                text=True).strip()
            self.assertEqual(loaded_id, self.prepared['agent_image'])

            # Copy prepared receipts into a fresh worker directory and rebind paths.
            worker_prepared_dir = root/'worker-prepared'
            worker_prepared_dir.mkdir()
            shutil.copyfile(self.prepared['prompt'], worker_prepared_dir/'prompt.jinja')
            shutil.copyfile(self.prepared['environment'], worker_prepared_dir/'environment.yaml')
            contract = copy.deepcopy(self.contract)
            contract['repetitions'] = 2
            contract['settings']['budget_policy'] = 'between-slot-soft'
            contract_path = worker_prepared_dir/'contract.json'
            contract_path.write_text(json.dumps(contract, indent=2, sort_keys=True))
            prepared = prepare_mod.relocate_prepared(
                self.prepared, worker_prepared_dir,
                source_root=self.prepared['source_root'],
                upstream_root=self.prepared['upstream_root'],
                problems_root=self.prepared['problems_root'],
            )
            src_readiness = Path(next(iter(self.prepared['tasks'].values()))['readiness']).parent
            if src_readiness.is_dir() and any(src_readiness.glob('*.json')):
                shutil.copytree(src_readiness, worker_prepared_dir/'readiness')
            else:
                runtime.preflight(contract, prepared, verify_sources=False, require_readiness=False)
                runtime.prepare_readiness(contract, prepared)
            full_plan = runtime.preflight(contract, prepared, verify_sources=False, require_readiness=True)

            shard_dirs = []
            with fixture.FixtureNetwork(self.provider), patch.dict(os.environ, {}, clear=False):
                os.environ.pop('BENCHMARK_BUDGET_STATE', None)
                for idx in (0, 1):
                    shard_plan = comparison.partition_plan(full_plan, idx, 2)
                    shard_out = root/f'shard-{idx}'
                    shard_report = comparison.dispatch(
                        shard_plan, contract, prepared, shard_out, runtime.run_slot,
                        budget_usd=5.0, shard_index=idx, shard_count=2)
                    self.assertEqual(shard_report['shard']['index'], idx)
                    self.assertEqual(shard_report['shard']['count'], 2)
                    self.assertEqual(shard_report['expected_records'], 4)
                    self.assertTrue(shard_report['comparison_valid'])
                    shard_dirs.append(shard_out)

            merged_out = root/'merged'
            merge_res = subprocess.run(
                [sys.executable, '-B', '-m', 'scripts.slopcodebench',
                 '--contract', str(contract_path),
                 '--merge-shards', str(shard_dirs[1]), str(shard_dirs[0]),
                 '--output', str(merged_out)],
                cwd=SOURCE, capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(merge_res.returncode, 0, merge_res.stderr)
            merged = json.loads(merge_res.stdout)
            self.assertEqual(merged['shard_count'], 2)
            self.assertEqual(merged['expected_records'], 8)
            self.assertTrue(merged['comparison_valid'])
            self.assertTrue(merged['cost_comparison_complete'])
            self.assertEqual(merged['paired']['both_resolved'], 4)
            leftovers = subprocess.check_output(['docker', 'ps', '-aq', '--filter', 'name=carry-scb-'], text=True)
            self.assertEqual(leftovers.strip(), '')
            leftover_volumes = subprocess.check_output(
                ['docker', 'volume', 'ls', '-q', '--filter', 'name=carry-scb-'], text=True)
            self.assertEqual(leftover_volumes.strip(), '')

    def test_actual_native_trace_helpers_use_owned_input_before_read_or_copy(self):
        runtime.activate_upstream(self.prepared)
        from slop_code.agent_runner.agents.codex.agent import CodexAgent
        old_usage, old_save = CodexAgent._read_latest_trace_usage, CodexAgent._save_codex_traces
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            root = Path(directory)
            raw = root/'regular'; raw.mkdir()
            payload = b'{"owned-fixture":true}\n'
            (raw/'trace.jsonl').write_bytes(payload)
            agent = object.__new__(CodexAgent)
            agent._trace_dir, agent._saved_trace_paths, agent.log = raw, set(), Mock()
            agent.pricing = None
            expected = old_usage(agent)
            destination = root/'native-copies'; destination.mkdir()
            with runtime.protected_runtimes({}, {}):
                self.assertEqual(agent._read_latest_trace_usage(), expected)
                agent._save_codex_traces(destination)
            copies = [p.read_bytes() for p in destination.rglob('*') if p.is_file()]
            self.assertEqual(copies, [payload])
            self.assertEqual(agent._trace_dir, raw)
            sentinel = root/'host-only'; sentinel.write_text('HARMLESS_HOST_ONLY_SENTINEL')
            for operation in ('usage', 'save'):
                with self.subTest(operation=operation):
                    bad = root/operation; bad.mkdir(); (bad/'bad.jsonl').symlink_to(sentinel)
                    agent._trace_dir, agent._saved_trace_paths = bad, set()
                    target = root/(operation+'-copies'); target.mkdir()
                    with runtime.protected_runtimes({}, {}):
                        with self.assertRaises(runtime.swebench_smoke.AgentArtifactError):
                            if operation == 'usage':
                                agent._read_latest_trace_usage()
                            else:
                                agent._save_codex_traces(target)
                    self.assertEqual(list(target.iterdir()), [])
                    self.assertEqual(agent._trace_dir, bad)
            self.assertIs(CodexAgent._read_latest_trace_usage, old_usage)
            self.assertIs(CodexAgent._save_codex_traces, old_save)

    def test_preflight_missing_or_changed_prepared_inputs_fails_without_model_network(self):
        config = copy.deepcopy(self.contract)
        prepared = copy.deepcopy(self.prepared)
        prepared['agent_image'] = 'mutable:latest'
        with self.assertRaisesRegex(ValueError, 'immutable'):
            runtime.preflight(config, prepared, verify_sources=False)
        config['settings']['codex_sha256'] = '0'*64
        with self.assertRaisesRegex(ValueError, 'native Codex binary'):
            runtime.preflight(config, self.prepared, verify_sources=False)
        prepared = copy.deepcopy(self.prepared)
        prepared['tasks']['synthetic_evolution']['definition_sha256'] = '0'*64
        with self.assertRaisesRegex(ValueError, 'problem definition'):
            runtime.preflight(self.contract, prepared, verify_sources=False)
        with patch.object(runtime, 'verify_checkout', side_effect=ValueError('wrong source')):
            with self.assertRaisesRegex(ValueError, 'wrong source'):
                runtime.preflight(self.contract, self.prepared)

    def test_readiness_cannot_authorize_a_different_official_policy(self):
        runtime.prepare_readiness(self.contract, self.prepared)
        changed = copy.deepcopy(self.contract)
        changed['settings']['scb_pass_policy'] = 'all-cases'
        with self.assertRaisesRegex(ValueError, 'readiness') as rejected:
            runtime.preflight(changed, self.prepared, verify_sources=False)
        (self.root/'readiness-policy-rejection.json').write_text(json.dumps({
            'evidence_kind': 'synthetic-fixture', 'performance_qualifier': 'rewrite-unproven',
            'source_commit': self.contract['source_commit'], 'prepared_policy': self.contract['settings']['scb_pass_policy'],
            'requested_policy': changed['settings']['scb_pass_policy'], 'error': str(rejected.exception)}, indent=2))

    def test_late_owned_reviewer_completion_reconciles_to_first_checkpoint(self):
        self.check_late_reviewer(1, 'late-reviewer')

    def test_final_capture_reconciles_owned_reviewer_completion_to_first_checkpoint(self):
        self.check_late_reviewer(2, 'late-reviewer-final')

    def check_late_reviewer(self, release_after, directory):
        contract, prepared = copy.deepcopy(self.contract), self.prepared
        contract['proxy']['CARRY_PROXY_CLASSIFIER_MODEL'] = 'gpt-6.1-sol'
        slot = next(s for s in comparison.build_plan(contract)['slots'] if s['name'] == 'compact')
        original_capture = runtime.proxy_benchmark.capture_evidence
        captures, child = [], None
        destination = self.root/directory
        def capture(network):
            nonlocal child
            if not captures:
                script = """fetch('http://127.0.0.1:8080/v1/responses', {
                  method:'POST', headers:{authorization:'Bearer '+process.env.BENCHMARK_SHADOW_TOKEN,
                    'content-type':'application/json','x-fixture-held-reviewer':'1'},
                  body:JSON.stringify({model:'gpt-6.1-sol',input:'owned delayed reviewer'})})
                  .then(async r=>{if(!r.ok)process.exit(1); console.log(await r.text())}).catch(()=>process.exit(1));"""
                child = subprocess.Popen(['docker', 'exec', network['proxy'], 'node', '-e', script],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                deadline = time.monotonic()+10
                while True:
                    summary = original_capture(network)
                    events = [json.loads(l) for l in (Path(network['state_dir'])/'benchmark-events.jsonl').read_text().splitlines()]
                    shadow = [e for e in events if e.get('actor') == 'shadow']
                    if shadow:
                        self.assertEqual([e['event'] for e in shadow], ['started'])
                        break
                    self.assertLess(time.monotonic(), deadline, 'owned shadow start not observed')
                    time.sleep(.05)
            elif len(captures) >= release_after:
                release = """fetch('https://api.openai.com/fixture/release-reviewer', {
                  headers:{authorization:'Bearer '+process.env.BENCHMARK_CLASSIFIER_KEY}})
                  .then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1));"""
                subprocess.run(['docker', 'exec', network['proxy'], 'node', '-e', release], check=True, timeout=10)
                stdout, stderr = child.communicate(timeout=10)
                self.assertEqual(child.returncode, 0, stderr)
                self.assertEqual(json.loads(stdout)['usage']['input_tokens'], 30)
                summary = original_capture(network)
            else:
                summary = original_capture(network)
            captures.append({'summary': summary, 'events': [json.loads(line) for line in
                (Path(network['state_dir'])/'benchmark-events.jsonl').read_text().splitlines()]})
            (destination/'capture-snapshots.json').write_text(json.dumps({
                'evidence_kind': 'synthetic-fixture', 'performance_qualifier': 'rewrite-unproven',
                'source_commit': contract['source_commit'], 'release_after': release_after,
                'captures': captures}, indent=2))
            return summary
        try:
            with fixture.FixtureNetwork(self.provider), patch.object(runtime.proxy_benchmark, 'capture_evidence', side_effect=capture):
                rows = runtime.run_slot(contract, slot, prepared, destination)
        finally:
            if child is not None and child.poll() is None:
                child.kill(); child.communicate(timeout=10)
        flattened = [e for row in rows for e in row['events']]
        summary = runtime.proxy_benchmark.summarize_events(flattened)
        self.assertTrue(summary['ledger_complete'], json.dumps(rows, indent=2))
        self.assertIsNotNone(summary['estimated_total_cost_usd'])
        self.assertEqual(summary['shadow']['completed_requests'], 1)
        self.assertGreater(summary['shadow']['observed_cost_usd'], 0)
        self.assertEqual(summary['primary']['completed_requests'], 3)
        self.assertEqual([e['event'] for e in rows[0]['events'] if e.get('actor') == 'shadow'], ['started', 'completed'])
        self.assertFalse([e for e in rows[1]['events'] if e.get('actor') == 'shadow'])


@unittest.skipUnless(os.environ.get('CARRY_SCB_HOSTED_FIXTURE') == '1', 'pinned official SCB source required')
class OfficialSnapshotBoundaryTests(unittest.TestCase):
    def test_actual_session_finishes_with_ignored_virtualenv_intact(self):
        self.check_session_snapshot_selection({})

    def test_actual_session_preserves_explicit_ignore_and_keep_precedence(self):
        for filters in ({'keep_globs': {'cfgpipe.py', '.venv/**', 'drop.pyc'}},
                        {'ignore_globs': {'.venv/*', '*.txt'}, 'keep_globs': {'*.py', '*.txt'}}):
            with self.subTest(filters=filters):
                self.check_session_snapshot_selection(filters)

    def check_session_snapshot_selection(self, filters):
        from types import SimpleNamespace
        import venv
        from slop_code.execution import snapshot as native
        from slop_code.execution.session import Session
        from slop_code.execution.workspace import Workspace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with Workspace(None, lambda cwd: native.Snapshot.from_directory(
                               cwd, env={}, save_path=root/'archives', **filters),
                           is_agent_infer=True) as workspace:
                cwd = workspace.working_dir
                (cwd/'cfgpipe.py').write_text('print("owned solution")\n')
                (cwd/'extra.txt').write_text('ordinary non-kept fixture')
                (cwd/'drop.pyc').write_bytes(b'officially ignored bytecode fixture')
                venv.EnvBuilder(with_pip=False, symlinks=True).create(cwd/'.venv')
                links = {p.relative_to(cwd): os.readlink(p) for p in (cwd/'.venv').rglob('*') if p.is_symlink()}
                self.assertTrue(links, 'fixture must contain actual interpreter symlinks')
                expected = native.Snapshot.from_directory(cwd, env={}, save_path=root/'baseline', **filters)
                session = Session(SimpleNamespace(type='docker'), workspace, is_agent_infer=True)
                failure = None
                with runtime.protected_runtimes({}, {}):
                    try:
                        session.finish_checkpoint(root/'completed')
                    except runtime.swebench_smoke.AgentArtifactError as error:
                        failure = error
                    self.assertIsNone(failure, 'officially ignored virtualenv must not abort checkpoint')
                    actual = workspace.initial_snapshot
                    self.assertEqual(actual.extract_contents(), expected.extract_contents())
                    self.assertEqual(actual.matched_paths, expected.matched_paths)
                    self.assertEqual(actual.other_paths, expected.other_paths)
                    self.assertEqual((root/'completed/cfgpipe.py').read_bytes(), (cwd/'cfgpipe.py').read_bytes())
                    self.assertFalse((root/'completed/.venv').exists())
                    self.assertEqual({p.relative_to(cwd): os.readlink(p) for p in (cwd/'.venv').rglob('*')
                                      if p.is_symlink()}, links)

    def test_actual_snapshot_never_reopens_an_agent_parent_after_discovery(self):
        from slop_code.execution import snapshot as native
        original = native.Snapshot.__dict__['from_directory']
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root/'agent'; (raw/'sub').mkdir(parents=True)
            (raw/'sub/payload').write_bytes(b'agent solution')
            outside = root/'host'; outside.mkdir()
            sentinel = b'HARMLESS_HOST_ONLY_SENTINEL'
            (outside/'payload').write_bytes(sentinel)
            publish = runtime.swebench_smoke.publish_agent_artifacts
            def replace_parent_after_publication(source, destination, **kwargs):
                result = publish(source, destination, **kwargs)
                (raw/'sub').rename(raw/'previous')
                (raw/'sub').symlink_to(outside, target_is_directory=True)
                return result
            with runtime.protected_runtimes({}, {}), \
                 patch.object(runtime.swebench_smoke, 'publish_agent_artifacts',
                              side_effect=replace_parent_after_publication):
                captured = native.Snapshot.from_directory(raw, env={})
                contents = captured.extract_contents()
                self.assertNotIn(sentinel, contents.values())
                self.assertEqual(contents[Path('sub/payload')], b'agent solution')
                self.assertEqual(captured.path, raw)
                self.assertFalse(captured.archive.is_relative_to(raw))
            self.assertIs(native.Snapshot.__dict__['from_directory'], original)

    def test_actual_snapshot_rejects_parent_swap_before_selected_copy(self):
        from slop_code.execution import snapshot as native
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root/'agent'; (raw/'sub').mkdir(parents=True)
            (raw/'sub/payload').write_bytes(b'agent solution')
            outside = root/'host'; outside.mkdir()
            sentinel = b'HARMLESS_HOST_ONLY_SENTINEL'
            (outside/'payload').write_bytes(sentinel)
            walk = native._walk_candidates
            def replace_selected_parent(cwd, *args, **kwargs):
                result = walk(cwd, *args, **kwargs)
                (raw/'sub').rename(raw/'previous')
                (raw/'sub').symlink_to(outside, target_is_directory=True)
                return result
            with runtime.protected_runtimes({}, {}), \
                 patch.object(native, '_walk_candidates', side_effect=replace_selected_parent), \
                 patch.object(native.tarfile, 'open') as archive:
                with self.assertRaises(runtime.swebench_smoke.AgentArtifactError):
                    native.Snapshot.from_directory(raw, env={})
                archive.assert_not_called()
                self.assertEqual((outside/'payload').read_bytes(), sentinel)
            self.assertIs(native._walk_candidates, walk)

    def test_snapshot_failure_resumes_every_successfully_frozen_runtime(self):
        from slop_code.execution import runtime as registry, snapshot as native
        from slop_code.execution.docker_runtime.streaming import DockerStreamingRuntime
        original_walk = native._walk_candidates
        for failure in ('freeze', 'copy'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory, \
                 patch.object(DockerStreamingRuntime, '__init__', return_value=None), \
                 patch.object(DockerStreamingRuntime, 'cleanup'), \
                 patch.object(runtime.swebench_smoke, 'force_remove_container'), \
                 patch.object(runtime.swebench_smoke, 'publish_agent_artifacts') as publish, \
                 patch.object(native.tarfile, 'open') as archive, runtime.protected_runtimes({}, {}):
                agents = [registry.STREAMING_RUNTIME_REGISTRY['docker']() for _ in range(2)]
                for agent in agents:
                    agent._container = Mock()
                if failure == 'freeze':
                    agents[1]._container.pause.side_effect = RuntimeError('owned freeze refused')
                else:
                    publish.side_effect = runtime.swebench_smoke.AgentArtifactError('owned copy refused')
                with self.assertRaisesRegex((RuntimeError, runtime.swebench_smoke.AgentArtifactError), 'owned .* refused'):
                    native.Snapshot.from_directory(Path(directory), env={})
                agents[0]._container.unpause.assert_called_once()
                if failure == 'freeze':
                    agents[1]._container.unpause.assert_not_called()
                    publish.assert_not_called()
                else:
                    agents[1]._container.unpause.assert_called_once()
                archive.assert_not_called()
                self.assertIs(native._walk_candidates, original_walk)

    def test_actual_snapshot_rejects_existing_links_before_native_archive(self):
        from slop_code.execution import snapshot as native
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root/'agent'; raw.mkdir()
            outside = root/'host'; outside.write_text('HARMLESS_HOST_ONLY_SENTINEL')
            (raw/'payload').symlink_to(outside)
            with runtime.protected_runtimes({}, {}), patch.object(native.tarfile, 'open') as archive:
                with self.assertRaises(runtime.swebench_smoke.AgentArtifactError):
                    native.Snapshot.from_directory(raw, env={})
                archive.assert_not_called()


if __name__ == '__main__':
    unittest.main()
