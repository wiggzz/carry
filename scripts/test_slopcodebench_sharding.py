"""Tests for deterministic SlopCodeBench sharding, relocation, and exact-denominator merge."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import benchmark_comparison as comparison
from scripts import slopcodebench as scb
from scripts import slopcodebench_prepare as prepare_mod
from scripts import test_slopcodebench_cohort as cohort_tests

SOURCE = Path(__file__).resolve().parents[1]


class ShardingPlanAndMergeTests(unittest.TestCase):
    def contract(self, *, repetitions=3):
        cfg = cohort_tests.CohortOutcomeTests().configuration()
        cfg['repetitions'] = repetitions
        return cfg

    def test_partition_plan_reconstructs_frozen_order_without_omissions_or_duplicates(self):
        cfg = self.contract(repetitions=3)
        full_plan = scb.plan(cfg)
        # 2 problems x 3 repetitions = 6 pairs (12 slots)
        for shard_count in (1, 2, 4, 6):
            with self.subTest(shard_count=shard_count):
                reconstructed_slots = []
                total_expected = 0
                for idx in range(shard_count):
                    shard = comparison.partition_plan(full_plan, idx, shard_count)
                    self.assertEqual(shard['contract_sha256'], full_plan['contract_sha256'])
                    self.assertEqual(shard['shard'], {
                        'index': idx,
                        'count': shard_count,
                        'total_expected_records': full_plan['expected_records'],
                    })
                    self.assertGreater(len(shard['slots']), 0)
                    # Every shard must keep paired direct/compact arms together.
                    by_pair = {}
                    for slot in shard['slots']:
                        by_pair.setdefault((slot['repetition'], slot['task_id']), set()).add(slot['name'])
                    for arms in by_pair.values():
                        self.assertEqual(arms, {'direct', 'compact'})
                    reconstructed_slots.extend(shard['slots'])
                    total_expected += shard['expected_records']
                self.assertEqual(reconstructed_slots, full_plan['slots'])
                self.assertEqual(total_expected, full_plan['expected_records'])

    def test_partition_plan_rejects_invalid_and_empty_shard_bounds(self):
        full_plan = scb.plan(self.contract(repetitions=2))  # 4 pairs
        for idx, count in [(0, 0), (-1, 2), (2, 2), (0, 5), (True, 2), (0, True)]:
            with self.subTest(idx=idx, count=count):
                with self.assertRaises(ValueError):
                    comparison.partition_plan(full_plan, idx, count)

    def test_shard_matrix_clamps_to_pair_count_and_never_exceeds_budget(self):
        full_plan = scb.plan(self.contract(repetitions=3))  # 6 pairs
        matrix = comparison.build_shard_matrix(full_plan, max_shards=18, budget_usd=10)
        self.assertEqual(matrix['shard_count'], 6)
        self.assertEqual(len(matrix['include']), 6)
        self.assertEqual([item['index'] for item in matrix['include']], list(range(6)))
        self.assertGreater(matrix['per_shard_budget_usd'], 0)
        self.assertLessEqual(matrix['per_shard_budget_usd'] * matrix['shard_count'], 10.0)

        capped = comparison.build_shard_matrix(full_plan, max_shards=4, budget_usd=10)
        self.assertEqual(capped['shard_count'], 4)
        self.assertEqual(len(capped['include']), 4)
        self.assertLessEqual(capped['per_shard_budget_usd'] * 4, 10.0)

        for bad_shards, bad_budget in [(0, 10), (37, 10), (2, 0), (2, -1), (2, float('nan'))]:
            with self.subTest(bad_shards=bad_shards, bad_budget=bad_budget):
                with self.assertRaises(ValueError):
                    comparison.build_shard_matrix(full_plan, max_shards=bad_shards, budget_usd=bad_budget)

    def test_sharded_dispatch_and_merge_match_unsharded_report_and_fail_closed(self):
        cfg = self.contract(repetitions=3)
        full_plan = scb.plan(cfg)
        helper = cohort_tests.CohortOutcomeTests()
        all_rows = helper.records(full_plan)
        by_ns = {}
        for row in all_rows:
            by_ns.setdefault(row['namespace'], []).append(row)

        def runner(contract, slot, prepared, output):
            return copy.deepcopy(by_ns[slot['namespace']])

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            root = Path(directory)
            unsharded = comparison.dispatch(full_plan, cfg, {}, root/'unsharded', runner, budget_usd=10)

            shard_count = 4
            shard_dirs = []
            seen_slots = []
            for idx in range(shard_count):
                shard_plan = comparison.partition_plan(full_plan, idx, shard_count)
                shard_dir = root/f'shard-{idx}'
                def shard_runner(contract, slot, prepared, output):
                    seen_slots.append(slot['namespace'])
                    return copy.deepcopy(by_ns[slot['namespace']])
                comparison.dispatch(shard_plan, cfg, {}, shard_dir, shard_runner,
                                    budget_usd=2.5, shard_index=idx, shard_count=shard_count)
                shard_dirs.append(shard_dir)
            self.assertEqual(seen_slots, [s['namespace'] for s in full_plan['slots']])

            # Pass shards out of order; merger must canonicalize by shard index.
            merged = comparison.merge_shards(cfg, full_plan, list(reversed(shard_dirs)), root/'merged')
            for key in ('arms', 'paired', 'checkpoints', 'problem_attempts', 'per_problem',
                        'expected_records', 'comparison_valid', 'cost_comparison_complete',
                        'performance_qualifier'):
                self.assertEqual(merged[key], unsharded[key], key)
            self.assertEqual(merged['shard_count'], shard_count)
            self.assertEqual(json.loads((root/'merged/plan.json').read_text()), full_plan)
            self.assertEqual(json.loads((root/'merged/contract.json').read_text()), cfg)

            # Fail closed on missing shard, duplicate shard, tampered contract, or dropped record.
            with self.assertRaisesRegex(ValueError, 'shard'):
                comparison.merge_shards(cfg, full_plan, shard_dirs[:-1], root/'missing')
            with self.assertRaisesRegex(ValueError, 'shard'):
                comparison.merge_shards(cfg, full_plan, [*shard_dirs[:-1], shard_dirs[0]], root/'dup-shard')

            bad_contract_dir = root/'bad-contract'
            bad_contract_dir.mkdir()
            for item in shard_dirs[0].iterdir():
                (bad_contract_dir/item.name).write_bytes(item.read_bytes())
            mutated = copy.deepcopy(cfg); mutated['repetitions'] = 1
            (bad_contract_dir/'contract.json').write_text(json.dumps(mutated))
            with self.assertRaisesRegex(ValueError, 'contract'):
                comparison.merge_shards(cfg, full_plan, [bad_contract_dir, *shard_dirs[1:]], root/'bad-c-out')

            bad_records_dir = root/'bad-records'
            bad_records_dir.mkdir()
            for item in shard_dirs[0].iterdir():
                (bad_records_dir/item.name).write_bytes(item.read_bytes())
            lines = (bad_records_dir/'records.jsonl').read_text().splitlines()
            (bad_records_dir/'records.jsonl').write_text('\n'.join(lines[:-1])+'\n')
            with self.assertRaises(ValueError):
                comparison.merge_shards(cfg, full_plan, [bad_records_dir, *shard_dirs[1:]], root/'bad-r-out')

    def test_relocate_prepared_rebinds_runner_paths_and_preserves_digests(self):
        original = {
            'source_root': '/old/source',
            'upstream_root': '/old/upstream',
            'problems_root': '/old/problems',
            'agent_image': 'sha256:'+'1'*64,
            'evaluator_image': 'sha256:'+'1'*64,
            'gateway_image': 'sha256:'+'2'*64,
            'carry_image': 'sha256:'+'1'*64,
            'prompt': '/old/prepared/prompt.jinja',
            'environment': '/old/prepared/environment.yaml',
            'selection': '/old/prepared/selection.json',
            'evaluator_identity': {'policy': 'v1'},
            'dependency_preparation': {'policy': 'v2'},
            'tasks': {
                'cfgpipe': {'definition_sha256': 'a'*64, 'readiness': '/old/prepared/readiness/cfgpipe.json'},
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            relocated = prepare_mod.relocate_prepared(
                original, root/'prepared',
                source_root=root/'src', upstream_root=root/'up', problems_root=root/'probs')
            self.assertEqual(relocated['source_root'], str((root/'src').resolve()))
            self.assertEqual(relocated['upstream_root'], str((root/'up').resolve()))
            self.assertEqual(relocated['problems_root'], str((root/'probs').resolve()))
            self.assertEqual(relocated['prompt'], str((root/'prepared/prompt.jinja').resolve()))
            self.assertEqual(relocated['environment'], str((root/'prepared/environment.yaml').resolve()))
            self.assertEqual(relocated['selection'], str((root/'prepared/selection.json').resolve()))
            self.assertEqual(relocated['tasks']['cfgpipe']['readiness'],
                             str((root/'prepared/readiness/cfgpipe.json').resolve()))
            self.assertEqual(relocated['tasks']['cfgpipe']['definition_sha256'], 'a'*64)
            self.assertEqual(relocated['agent_image'], original['agent_image'])
            self.assertEqual(relocated['evaluator_identity'], original['evaluator_identity'])

    def test_cli_shard_matrix_and_merge_commands(self):
        cfg = self.contract(repetitions=2)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            contract_path = root/'contract.json'
            contract_path.write_text(json.dumps(cfg))
            res = subprocess.run(
                [sys.executable, '-B', '-m', 'scripts.slopcodebench',
                 '--contract', str(contract_path), '--shard-matrix', '--max-shards', '3', '--budget-usd', '10'],
                cwd=SOURCE, capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, res.stderr)
            matrix = json.loads(res.stdout)
            self.assertEqual(matrix['shard_count'], 3)
            self.assertEqual(len(matrix['include']), 3)

            res_shard = subprocess.run(
                [sys.executable, '-B', '-m', 'scripts.slopcodebench',
                 '--contract', str(contract_path), '--shard-index', '1', '--shard-count', '3'],
                cwd=SOURCE, capture_output=True, text=True, check=False)
            self.assertEqual(res_shard.returncode, 0, res_shard.stderr)
            shard_plan = json.loads(res_shard.stdout)
            self.assertEqual(shard_plan['shard']['index'], 1)
            self.assertEqual(shard_plan['shard']['count'], 3)


if __name__ == '__main__':
    unittest.main()
