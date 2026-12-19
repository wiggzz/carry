#!/usr/bin/env python3
"""Frozen direct/Carry paired plans and native-receipt reports; no dispatch."""
import argparse
import hashlib
import json
import math
import re
from collections import Counter
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from statistics import median

try:
    from proxy_benchmark import summarize_events, validate_config
except ModuleNotFoundError:
    from scripts.proxy_benchmark import summarize_events, validate_config

ARMS = ({'name': 'direct', 'proxy_mode': 'disabled'},
        {'name': 'compact', 'proxy_mode': 'compact'})


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode()).hexdigest()


def validate_selection(selection, repetitions, benchmark):
    if type(repetitions) is not int or not 1 <= repetitions <= 100:
        raise ValueError('repetitions must be 1..100')
    if not isinstance(selection, list) or not selection or len({task['id'] for task in selection}) != len(selection):
        raise ValueError('selection must contain unique tasks')
    for task in selection:
        if not re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9_.-]{0,199}', task['id']):
            raise ValueError('invalid task id')
        checkpoints = task['checkpoints']
        if not isinstance(checkpoints, list) or not checkpoints or len(set(checkpoints)) != len(checkpoints):
            raise ValueError('checkpoint order must be nonempty and unique')
        if any(not re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9_.-]{0,199}', cp) for cp in checkpoints):
            raise ValueError('invalid checkpoint id')
        if benchmark == 'swebench' and checkpoints != ['final']:
            raise ValueError('SWE-bench has one official final outcome')


def validate_contract(value):
    if value['schema_version'] != 1 or value['benchmark'] not in {'swebench', 'slopcodebench'}:
        raise ValueError('unsupported comparison contract')
    if value['evidence_kind'] not in {'synthetic-fixture', 'measured-benchmark'}:
        raise ValueError('evidence_kind must distinguish fixtures from measurements')
    for key in ('source_commit', 'runner_commit', 'dataset_commit'):
        if not re.fullmatch('[0-9a-f]{40}', value[key]):
            raise ValueError(f'{key} must be an immutable full commit')
    validate_selection(value['selection'], value['repetitions'], value['benchmark'])
    settings = value['settings']
    harness = settings.get('harness', 'codex')
    if harness != 'codex' and (harness != 'pi' or value['benchmark'] != 'slopcodebench'):
        raise ValueError('unsupported benchmark harness')
    for key in (f'{harness}_sha256', 'prompt_sha256'):
        if not re.fullmatch('[0-9a-f]{64}', settings.get(key, '')):
            raise ValueError(f'{key} must be SHA256')
    for key in ('environment_digest', 'harness_digest', 'gateway_digest', 'carry_digest'):
        if not re.fullmatch('sha256:[0-9a-f]{64}', settings[key]):
            raise ValueError(f'{key} must be an immutable OCI digest')
    for key in (f'{harness}_version', 'model', 'reasoning'):
        if not isinstance(settings.get(key), str) or not settings[key].strip():
            raise ValueError(f'{key} must be explicit')
    if settings['auth_mode'] != 'api-key':
        raise ValueError('this protected comparison contract supports API-key auth only')
    if not isinstance(settings['native_config'], dict):
        raise ValueError('native_config must explicitly freeze native settings')
    for key, minimum in (('timeout_seconds', 1), ('retries', 0), ('concurrency', 1)):
        if type(settings[key]) is not int or settings[key] < minimum:
            raise ValueError(f'invalid {key}')
    proxy = value.get('proxy', {})
    if set(proxy) - set(validate_config({})) or 'CARRY_PROXY_MODE' in proxy:
        raise ValueError('proxy settings cannot change paired treatment ownership')
    validate_config({**proxy, 'CARRY_PROXY_MODE': 'compact', 'BENCHMARK_HARNESS': harness})
    return value


def build_plan(contract, *, include_off=False):
    validate_contract(contract)
    identity = fingerprint(contract)
    arms = [*ARMS]
    if include_off:
        arms.append({'name': 'forward-only', 'proxy_mode': 'off'})
    slots = []
    for repetition in range(contract['repetitions']):
        for task in contract['selection']:
            for arm in arms:
                key = [identity, repetition, task['id'], arm['name']]
                slots.append({'task_id': task['id'], 'repetition': repetition, **arm,
                              'checkpoints': task['checkpoints'], 'namespace': fingerprint(key)})
    return {'schema_version': 1, 'contract_sha256': identity,
            'selection_sha256': fingerprint(contract['selection']),
            'benchmark': contract['benchmark'], 'evidence_kind': contract['evidence_kind'],
            'arms': arms, 'slots': slots,
            'expected_records': sum(len(s['checkpoints']) for s in slots),
            'paid_dispatch': False}


def ordered_pairs(plan):
    """Canonical ordered (repetition, task_id) pairs so paired arms stay together."""
    return list(dict.fromkeys((slot['repetition'], slot['task_id']) for slot in plan['slots']))


def partition_plan(plan, shard_index, shard_count):
    """Deterministically slice a plan into contiguous paired shards."""
    if type(shard_count) is not int or type(shard_index) is not int:
        raise ValueError('shard_index and shard_count must be integers')
    pairs = ordered_pairs(plan)
    if not 1 <= shard_count <= len(pairs):
        raise ValueError(f'shard_count must be 1..{len(pairs)} (no empty shards)')
    if not 0 <= shard_index < shard_count:
        raise ValueError(f'shard_index must be 0..{shard_count - 1}')
    base, extra = divmod(len(pairs), shard_count)
    start = shard_index * base + min(shard_index, extra)
    end = start + base + (1 if shard_index < extra else 0)
    chosen = set(pairs[start:end])
    slots = [slot for slot in plan['slots'] if (slot['repetition'], slot['task_id']) in chosen]
    return {
        **plan,
        'slots': slots,
        'expected_records': sum(len(slot['checkpoints']) for slot in slots),
        'shard': {
            'index': shard_index,
            'count': shard_count,
            'total_expected_records': plan['expected_records'],
        },
    }


def build_shard_matrix(plan, *, max_shards, budget_usd):
    """Build a deterministic GitHub Actions matrix and conservative per-shard stop threshold."""
    if type(max_shards) is not int or not 1 <= max_shards <= 36:
        raise ValueError('max_shards must be an integer 1..36')
    if type(budget_usd) not in (int, float) or not math.isfinite(budget_usd) or not 0 < budget_usd <= 20:
        raise ValueError('budget_usd must be positive and at most 20')
    pairs = ordered_pairs(plan)
    if not pairs:
        raise ValueError('plan has no paired slots')
    shard_count = min(max_shards, len(pairs))
    per_shard = (Decimal(str(budget_usd)) / Decimal(shard_count)).quantize(Decimal('0.0001'), rounding=ROUND_DOWN)
    if per_shard <= 0:
        raise ValueError('per-shard budget threshold must be positive')
    include = []
    for idx in range(shard_count):
        shard = partition_plan(plan, idx, shard_count)
        shard_pairs = ordered_pairs(shard)
        tasks = list(dict.fromkeys(task_id for _, task_id in shard_pairs))
        reps = list(dict.fromkeys(rep for rep, _ in shard_pairs))
        if len(shard_pairs) == 1:
            rep, task_id = shard_pairs[0]
            label = f'{idx:02d}-{task_id}-r{rep}'
        else:
            label = f'{idx:02d}-{tasks[0]}+{len(shard_pairs) - 1}'
        include.append({
            'index': idx,
            'count': shard_count,
            'label': label,
            'tasks': tasks,
            'repetitions': reps,
        })
    return {
        'shard_count': shard_count,
        'per_shard_budget_usd': float(per_shard),
        'include': include,
    }


def measured_sum(rows, key):
    values = [row.get(key) for row in rows]
    if any(value is None for value in values):
        return None
    if any(type(value) not in (int, float) or not math.isfinite(value) or value < 0
           for value in values):
        raise ValueError(f'invalid measurement: {key}')
    return float(sum(Decimal(str(value)) for value in values))


def validate_records(plan, records):
    """Reconcile exact planned checkpoint identities before aggregation or spend."""
    expected = {(s['namespace'], cp): s for s in plan['slots'] for cp in s['checkpoints']}
    if (len(expected) != sum(len(s['checkpoints']) for s in plan['slots'])
            or len(expected) != plan['expected_records']
            or len({s['namespace'] for s in plan['slots']}) != len(plan['slots'])):
        raise ValueError('invalid fixed-denominator plan')
    rows = {}
    for row in records:
        key = (row['namespace'], row['checkpoint'])
        if key not in expected or key in rows or row['contract_sha256'] != plan['contract_sha256']:
            raise ValueError('duplicate, unknown or source-mismatched record')
        slot = expected[key]
        # Namespace already binds task, arm and repetition. Legacy rows may
        # omit redundant labels, but a supplied label must never contradict it.
        for field, wanted in [('task_id', slot['task_id']), ('arm', slot['name']),
                              ('repetition', slot['repetition'])]:
            if field in row and (type(row[field]) is not type(wanted) or row[field] != wanted):
                raise ValueError('record identity differs from its planned slot')
        if row['status'] not in {'evaluated', 'agent-failed', 'agent-timeout',
                                 'infrastructure-error', 'evaluation-error', 'not-run'}:
            raise ValueError('unknown terminal status')
        resolved = row['resolved']
        if resolved is not None and type(resolved) is not bool:
            raise ValueError('resolved must be official boolean or unknown')
        if row['status'] != 'evaluated' and resolved is True:
            raise ValueError('resolved requires official evaluation evidence')
        if row['status'] == 'evaluated' and resolved is None:
            raise ValueError('evaluated record requires an official score')
        if not isinstance(row['events'], list) or not isinstance(row['quality'], dict):
            raise ValueError('native events and official quality metrics are required')
        rows[key] = row
    if rows.keys() != expected.keys():
        raise ValueError('incomplete fixed denominator')
    return expected, rows


def summarize_arm(selected):
    native = summarize_events([event for row in selected for event in row['events']])
    complete = all(summarize_events(row['events'])['estimated_total_cost_usd'] is not None for row in selected)
    counts = Counter(row['status'] for row in selected)
    report = {'denominator': len(selected),
              'resolved': sum(row['resolved'] is True for row in selected),
              'unknown_scores': sum(row['resolved'] is None for row in selected),
              'failed_pi_invocations': sum(row.get('pi_inference_failed') is True for row in selected),
              'infrastructure_errors': sum(counts[k] for k in ('infrastructure-error', 'evaluation-error', 'not-run')),
              'terminal_statuses': dict(counts), 'native': native,
              'estimated_api_usd': native['estimated_total_cost_usd'] if complete else None,
              'observed_api_usd_lower_bound': native['observed_cost_lower_bound_usd']}
    for metric in ('agent_seconds', 'setup_seconds', 'evaluation_seconds', 'task_wall_seconds',
                   'selected_rewrites', 'dispatched_rewrites', 'committed_rewrites', 'native_compactions'):
        report[metric] = measured_sum(selected, metric)
    report['median_agent_seconds'] = (None if report['agent_seconds'] is None
                                     else median(row['agent_seconds'] for row in selected))
    return report


def spread(values):
    """Do not silently turn incomplete attempts into a successful subset."""
    unknown = sum(value is None for value in values)
    return {'count': len(values), 'unknown': unknown,
            **({key: None for key in ('mean', 'median', 'min', 'max', 'range')} if unknown else {
                'mean': sum(values)/len(values), 'median': median(values),
                'min': min(values), 'max': max(values), 'range': max(values)-min(values)})}


def summarize(plan, records):
    """Keep every terminal outcome; trusted native receipts are not invoices."""
    expected, rows = validate_records(plan, records)
    arms = {arm['name']: summarize_arm([rows[key] for key, slot in expected.items()
                                      if slot['name'] == arm['name']]) for arm in plan['arms']}
    invalid = any(a['infrastructure_errors'] or a['unknown_scores'] for a in arms.values())
    incomplete_pi = any(a['failed_pi_invocations'] for a in arms.values())
    paired = Counter()
    checkpoints = []
    attempts = []
    by_task = {(s['task_id'], s['repetition'], s['name']): s for s in plan['slots']}
    for (task, rep, arm), slot in by_task.items():
        if arm != 'direct':
            continue
        other = by_task[(task, rep, 'compact')]
        attempt = {'task_id': task, 'repetition': rep, 'arms': {}}
        for name in ('direct', 'compact'):
            arm_slot = by_task[(task, rep, name)]
            selected = [rows[(arm_slot['namespace'], cp)] for cp in arm_slot['checkpoints']]
            result = summarize_arm(selected)
            result.update(namespace=arm_slot['namespace'],
                          checkpoint_solve_rate=None if result['unknown_scores'] else result['resolved']/len(selected),
                          whole_problem_resolved=None if result['unknown_scores'] else all(row['resolved'] for row in selected))
            attempt['arms'][name] = result
        for metric in ('estimated_api_usd', 'checkpoint_solve_rate', 'agent_seconds', 'task_wall_seconds'):
            a, b = (attempt['arms'][name][metric] for name in ('direct', 'compact'))
            attempt['compact_minus_direct_'+metric] = None if a is None or b is None else b-a
        attempts.append(attempt)
        for checkpoint in slot['checkpoints']:
            direct, compact = rows[(slot['namespace'], checkpoint)], rows[(other['namespace'], checkpoint)]
            a, b = direct['resolved'], compact['resolved']
            label = ('unknown' if None in (a, b) else 'both_resolved' if a and b
                     else 'direct_only_resolved' if a else 'compact_only_resolved' if b
                     else 'neither_resolved')
            paired[label] += 1
            checkpoints.append({'task_id': task, 'repetition': rep, 'checkpoint': checkpoint,
                                'direct_resolved': a, 'compact_resolved': b,
                                'direct_quality': direct['quality'], 'compact_quality': compact['quality']})
    for key in ('both_resolved', 'direct_only_resolved', 'compact_only_resolved', 'neither_resolved', 'unknown'):
        paired.setdefault(key, 0)
    for metric in ('agent_seconds', 'task_wall_seconds', 'estimated_api_usd'):
        a, b = arms['direct'][metric], arms['compact'][metric]
        paired['compact_minus_direct_' + metric] = None if a is None or b is None else b - a
    per_problem = []
    for task in dict.fromkeys(a['task_id'] for a in attempts):
        selected = [a for a in attempts if a['task_id'] == task]
        per_problem.append({'task_id': task, 'repetitions': len(selected),
            'paired_cost_delta_usd': spread([a['compact_minus_direct_estimated_api_usd'] for a in selected]),
            'paired_checkpoint_solve_rate_delta': spread([a['compact_minus_direct_checkpoint_solve_rate'] for a in selected]),
            'arms': {name: {metric: spread([a['arms'][name][metric] for a in selected])
                            for metric in ('estimated_api_usd', 'checkpoint_solve_rate', 'whole_problem_resolved', 'agent_seconds')}
                     for name in ('direct', 'compact')}})
    return {'schema_version': 1, 'contract_sha256': plan['contract_sha256'],
            'performance_qualifier': (
                'invalid-infrastructure-or-unknown-score' if invalid
                else 'incomplete-pi-invocation' if incomplete_pi
                else 'quality-confounded' if paired['direct_only_resolved'] or paired['compact_only_resolved']
                else 'rewrite-unproven' if not arms['compact']['committed_rewrites']
                else 'matched-official-outcomes-with-observed-rewrite'),
            'timing_basis': 'summed-checkpoint-intervals-not-cohort-wall',
            'benchmark': plan['benchmark'], 'evidence_kind': plan['evidence_kind'],
            **({'lifecycle': plan['lifecycle']} if 'lifecycle' in plan else {}),
            'expected_records': len(expected),
            'cost_basis': 'modeled-standard-api-usd-not-invoice',
            'infrastructure_cost_included': False, 'arms': arms, 'paired': dict(paired),
            'checkpoints': checkpoints,
            'problem_attempts': attempts, 'per_problem': per_problem,
            'repetition_unit': 'whole-problem-arm',
            'spread_qualifier': 'descriptive-only; three repetitions give coarse spread, not precise uncertainty',
            'comparison_valid': not (invalid or incomplete_pi),
            'cost_comparison_complete': all(a['estimated_api_usd'] is not None for a in arms.values()),
            'rewrite_efficacy_observed': bool(arms['compact']['committed_rewrites'])}


def dispatch(plan, contract, prepared, output, runner, *, budget_usd, shard_index=None, shard_count=None):
    """Shared bounded paired execution; the lane supplies its existing runner.

    The default shared authority escrows each gateway lifetime. Explicit SCB
    between-slot-soft contracts use only the combined stop threshold instead;
    neither path is a provider invoice.
    """
    import time
    import os
    if (shard_index is None) != (shard_count is None):
        raise ValueError('shard_index and shard_count must be supplied together')
    canonical = build_plan(contract, include_off=any(a['name'] == 'forward-only' for a in plan['arms']))
    if shard_index is not None:
        canonical = partition_plan(canonical, shard_index, shard_count)
    if any(plan.get(key) != value for key, value in canonical.items()):
        raise ValueError('execution plan differs from the frozen contract')
    try:
        from benchmark_budget import SpendingAuthority
    except ModuleNotFoundError:
        from scripts.benchmark_budget import SpendingAuthority
    authority_path = os.environ.get('BENCHMARK_BUDGET_STATE')
    soft_budget = (contract['benchmark'] == 'slopcodebench'
                   and contract['settings'].get('budget_policy') == 'between-slot-soft')
    if not authority_path and not soft_budget:
        raise ValueError('shared spending authority is required before paid dispatch')
    if soft_budget and authority_path:
        raise ValueError('soft-budget SCB must not inherit a separate escrow authority')
    authority = None if soft_budget else SpendingAuthority(authority_path).validate(cap_usd=budget_usd,
        measured=contract['evidence_kind'] == 'measured-benchmark')
    if type(budget_usd) not in (int, float) or not math.isfinite(budget_usd) or budget_usd <= 0:
        raise ValueError('an explicit positive budget-usd stop threshold is required')
    output.mkdir(parents=True, exist_ok=False)
    (output/'plan.json').write_text(json.dumps(plan, indent=2, sort_keys=True)+'\n')
    (output/'contract.json').write_text(json.dumps(contract, indent=2, sort_keys=True)+'\n')
    records, spent, stopped = [], Decimal(0), None
    started = time.monotonic()
    with (output/'records.jsonl').open('x') as sink:
        for slot in plan['slots']:
            if stopped:
                rows = [{'namespace': slot['namespace'], 'contract_sha256': plan['contract_sha256'],
                         'checkpoint': checkpoint, 'task_id': slot['task_id'], 'arm': slot['name'],
                         'status': 'not-run', 'resolved': None, 'quality': {}, 'events': [], 'error': stopped}
                        for checkpoint in slot['checkpoints']]
            else:
                try:
                    if authority is not None:
                        authority.validate()
                    rows = runner(contract, slot, prepared, output/slot['namespace'])
                    try:
                        validate_records({**plan, 'slots': [slot], 'expected_records': len(slot['checkpoints'])}, rows)
                    except (ValueError, KeyError, TypeError):
                        (output/f'invalid-records-{slot["namespace"]}.json').write_text(
                            json.dumps(rows, indent=2, sort_keys=True)+'\n')
                        raise ValueError('worker returned invalid fixed-denominator outcomes; retained diagnostics')
                except Exception as error:
                    rows = [{'namespace': slot['namespace'], 'contract_sha256': plan['contract_sha256'],
                             'checkpoint': checkpoint, 'task_id': slot['task_id'], 'arm': slot['name'],
                             'status': 'infrastructure-error', 'resolved': None, 'quality': {}, 'events': [],
                             'error': f'{type(error).__name__}: {error}'} for checkpoint in slot['checkpoints']]
                try:
                    if authority is not None:
                        authority.validate()
                except (ValueError, OSError) as error:
                    stopped = f'spending authority did not settle: {error}'
                if any(row['status'] in {'infrastructure-error', 'evaluation-error'} for row in rows):
                    stopped = 'infrastructure/evaluation failure; further model dispatch stopped'
                native = summarize_events([event for row in rows for event in row['events']])
                cost = native['estimated_total_cost_usd']
                if cost is None:
                    stopped = 'trusted usage incomplete; further model dispatch stopped'
                else:
                    spent += Decimal(str(cost))
                    if spent >= Decimal(str(budget_usd)):
                        stopped = 'between-slot budget threshold reached'
            for row in rows:
                sink.write(json.dumps(row, sort_keys=True, allow_nan=False)+'\n'); sink.flush()
            records.extend(rows)
    report = summarize(plan, records)
    report.update(cohort_wall_seconds=time.monotonic()-started, stop_reason=stopped,
                  budget_usd=budget_usd, budget_kind='between-slot-soft-not-hard-cap' if soft_budget
                  else 'shared-conservative-inflight-escrow-not-invoice')
    if shard_index is not None:
        report['shard'] = plan['shard']
    (output/'report.json').write_text(json.dumps(report, indent=2, sort_keys=True, allow_nan=False)+'\n')
    return report


def merge_shards(contract, full_plan, shard_dirs, output):
    """Reconcile every contiguous shard into one exact-denominator report, failing closed."""
    canonical = build_plan(contract, include_off=any(a['name'] == 'forward-only' for a in full_plan['arms']))
    if any(full_plan.get(key) != value for key, value in canonical.items()):
        raise ValueError('merge plan differs from the frozen contract')
    dirs = [Path(d) for d in shard_dirs]
    if not dirs:
        raise ValueError('at least one shard directory is required')
    by_index = {}
    expected_count = None
    for shard_dir in dirs:
        shard_contract = json.loads((shard_dir/'contract.json').read_text())
        if shard_contract != contract:
            raise ValueError(f'shard contract differs from frozen contract: {shard_dir}')
        shard_plan = json.loads((shard_dir/'plan.json').read_text())
        meta = shard_plan.get('shard')
        if not isinstance(meta, dict):
            raise ValueError(f'missing shard metadata: {shard_dir}')
        idx, count = meta.get('index'), meta.get('count')
        if type(idx) is not int or type(count) is not int or count < 1 or not 0 <= idx < count:
            raise ValueError(f'invalid shard identity: {shard_dir}')
        if expected_count is None:
            expected_count = count
        elif count != expected_count:
            raise ValueError('shard_count disagrees across shard artifacts')
        if idx in by_index:
            raise ValueError(f'duplicate shard index {idx}')
        expected_shard_plan = partition_plan(full_plan, idx, count)
        if any(shard_plan.get(key) != value for key, value in expected_shard_plan.items()):
            raise ValueError(f'shard {idx} plan differs from canonical partition')
        rows = [json.loads(line) for line in (shard_dir/'records.jsonl').read_text().splitlines() if line.strip()]
        validate_records(expected_shard_plan, rows)
        shard_report = None
        report_path = shard_dir/'report.json'
        if report_path.is_file():
            shard_report = json.loads(report_path.read_text())
        by_index[idx] = (rows, shard_report)
    if expected_count != len(dirs) or set(by_index) != set(range(expected_count)):
        missing = sorted(set(range(expected_count or 0)) - set(by_index))
        raise ValueError(f'incomplete shard set; missing shard indices: {missing}')
    merged_rows = []
    shard_summaries = []
    for idx in range(expected_count):
        rows, shard_report = by_index[idx]
        merged_rows.extend(rows)
        shard_summaries.append({
            'index': idx,
            'records': len(rows),
            'stop_reason': shard_report.get('stop_reason') if isinstance(shard_report, dict) else None,
            'budget_usd': shard_report.get('budget_usd') if isinstance(shard_report, dict) else None,
            'wall_seconds': shard_report.get('cohort_wall_seconds') if isinstance(shard_report, dict) else None,
        })
    report = summarize(full_plan, merged_rows)
    walls = [s['wall_seconds'] for s in shard_summaries if s['wall_seconds'] is not None]
    budgets = [s['budget_usd'] for s in shard_summaries if s['budget_usd'] is not None]
    stop_reasons = [f'shard {s["index"]}: {s["stop_reason"]}' for s in shard_summaries if s['stop_reason']]
    report.update(
        shard_count=expected_count,
        shards=shard_summaries,
        max_shard_wall_seconds=max(walls) if walls else None,
        sum_shard_wall_seconds=sum(walls) if walls else None,
        budget_usd=float(sum(Decimal(str(b)) for b in budgets)) if len(budgets) == expected_count else None,
        budget_kind='per-shard-between-slot-soft-not-hard-cap',
        stop_reason='; '.join(stop_reasons) if stop_reasons else None,
    )
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    (output/'plan.json').write_text(json.dumps(full_plan, indent=2, sort_keys=True)+'\n')
    (output/'contract.json').write_text(json.dumps(contract, indent=2, sort_keys=True)+'\n')
    (output/'records.jsonl').write_text(
        ''.join(json.dumps(row, sort_keys=True, allow_nan=False)+'\n' for row in merged_rows))
    (output/'report.json').write_text(json.dumps(report, indent=2, sort_keys=True, allow_nan=False)+'\n')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--contract', type=Path, required=True)
    parser.add_argument('--include-off', action='store_true', help='optional transport diagnostic')
    parser.add_argument('--records', type=Path, help='offline trusted checkpoint JSONL')
    args = parser.parse_args()
    try:
        result = build_plan(json.loads(args.contract.read_text()), include_off=args.include_off)
        if args.records:
            result = summarize(result, [json.loads(line) for line in args.records.read_text().splitlines()
                                        if line.strip()])
    except (ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
