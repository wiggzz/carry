# Paired Codex raw / Carry benchmarks

These adapters compare **native Codex through a trusted direct gateway**
(`disabled`) with the same native Codex through Carry (`compact`) on SWE-bench
and the pinned official SlopCodeBench runner. `off` is an optional proxy
**diagnostic**, not raw Codex. Both arms retain scoped client authentication and
trusted native provider receipts. Ordinary disabled-mode callers are unchanged;
trusted direct is enabled only inside these benchmark workers. Protected paired
callers also freeze exact catalog primary/reviewer models at the gateway; a scoped
token cannot select another model or role. Ordinary gateway callers do not opt in.

Agent-owned raw output lives in private worker scratch, never in the published
result tree. A validation failure can leave root-owned or readonly entries behind;
rejecting them is not a cleanup guarantee. Only bounded, rooted no-follow reads
are materialized as host-owned regular publication copies, including failed-agent
paths. SCB's pinned native Codex trace parser/copier runs unchanged over that same
kind of private owned snapshot, before it can follow agent-controlled paths. The
original trace root and scoped native methods are restored after collection.

Agent output import rejects symlinks, hardlinks, special files and oversized
artifacts on successful and failed worker paths. Receipt-capture loss remains
sticky: known charges survive as a lower bound but total cost stays unknown and
subsequent slots stop. SCB assigns each request to its first observed checkpoint
and reconciles later lifecycle receipts there, including the final capture.
Gold readiness is bound to the selected official pass policy; changing policy
requires new readiness. These checks do not replace a provider-side spending cap.

Preparation remains trusted operator input, not an authenticated attestation.
In particular, the SWE exported harness bundle is checked against the preparer's
bundle checksum while the native version/hash check runs inside the pinned image;
a trusted preparer can reseal a different export. This limitation is not agent
permission and is not qualified by synthetic execution.

No model results are included here. CI uses owned synthetic native executables,
tasks, and a TLS provider; it exercises the real adapters, network containment,
upstream runner and graders, but cannot establish savings, speed or quality on
real tasks. A compact request is not proof of a selected/dispatched/committed
rewrite. Reports keep unknown counters null and qualify rewrite-unproven runs.

## Workflow ownership and study expansion

SCB runs through `run-slopcodebench.yml` ("Official SCB paired Codex"), not
`run-swebench.yml`. The suites share the existing trusted gateway/container
runtime in `swebench_smoke.py`, plus the legacy `swe-bench` GitHub Environment.
Those shared implementation and secret-boundary names do not select the grader.
Keep suite-specific workflow names; a future shared-runtime rename should be
atomic across imports, packaging and tests, while an Environment rename also
needs deliberate secret/protection/OIDC migration. Neither rename is needed to
run the existing SCB lane correctly.

Hosted preparation accepts `selection` (a JSON path in the checked-out source)
and `repetitions` workflow inputs. Defaults retain the complete `cfgpipe` pilot
and one repetition; use at least three for variability. `execute_paid=false`
remains the default: preparation/gold readiness never authorizes model spend.
The CLI equivalents are `--selection PATH --repetitions 3` on
`python -B -m scripts.slopcodebench_prepare`. The source-pinned
`benchmarks/slopcodebench/luna-cohort.json` selects six previously proposed
problems and their complete 32 checkpoints for dependency/gold qualification;
use `execute_paid=false`. It is not model-run approval, a measured long-context
stratum, or a renewed spend allowance.

A multi-problem selection keeps the pilot's `runner_commit`, `problems_commit`,
`primary_model`, `primary_reasoning`, `reviewer_model` and `reviewer_reasoning`,
and replaces `problem`, `problem_tree_sha`, `checkpoints` and the pilot's annotated
outcome count with `problems`: an ordered list of objects containing `id`,
`problem_tree_sha` (the pinned full Git tree), and every ordered checkpoint name.
The preparer checks each tree and complete official checkpoint order, warms each
problem's actual dependency set, and runs the existing official offline gold path
for every selected problem. Repetitions share trusted dependency preparation,
not an agent workspace, HOME, session or cache. The original sequential official
runner owns the entire checkpoint chain within each whole-problem arm attempt.
Native deadlines and progression/correctness policies are unchanged.

The frozen contract binds the selection metadata hash. Execution and workflow
acceptance reconstruct the canonical plan rather than trusting an outcome-count
annotation: every planned namespace/checkpoint must occur exactly once, supplied
task/arm/repetition labels must match, and source/selection drift is rejected.
A malformed worker result is retained as diagnostic evidence, converted to an
unknown infrastructure outcome for its full slot, and stops further dispatch;
it is never silently retried. Unknown cost remains unknown, with observed lower
bounds retained separately.

Reports include `problem_attempts` (each problem/repetition's two arms, terminal
statuses, all-in native primary+reviewer tariff estimates, official checkpoint
solve rates and whole-problem outcomes), checkpoint-level paired quality, and
`per_problem` mean/median/min/max/range across repetitions. Missing scores or
costs keep their spread unknown instead of selecting only successful attempts.
Three repetitions give coarse descriptive spread, not precise uncertainty.
Raw checkpoint-native events remain available for direct-baseline peak and
cumulative input, response counts and cache-share reconstruction; checkpoint
count/difficulty are only selection proxies, not measured trajectory lengths.
Predeclare longer-chain candidates independently of Carry outcomes, retain
negative/zero/failure/timeout results, and do not pad context or reset within a
problem to manufacture savings. Preserve Luna primary/Luna reviewer first;
any later 6.1 sol-primary comparison keeps Luna reviewer, freezes a separate
cohort, and must not be pooled with the first model cohort.

Local synthetic executor tests exercise preparation, workflow shell,
readiness/preflight and canonical dispatch/run_slot. They are not official gold
qualification, full native Docker isolation evidence, or measured model quality.
Before paid work, require source-bound hosted CI/native qualification, actual
official gold for the complete selected set, review and separate total-cohort
spend authority. The 360-minute hosted ceiling and preparation phase ceiling
still apply; calculate the full native-deadline envelope before selecting a
larger cohort rather than shortening trajectories to make it fit.

## Safe first commands

From the clean pinned Carry checkout, these commands only print a plan:

```sh
python3 scripts/swebench_comparison.py --contract /absolute/swe-contract.json
python3 scripts/slopcodebench.py --contract /absolute/scb-contract.json
```

They validate the shared contract without creating workers, fetching a dataset,
starting Docker, or calling a provider. `--help` works without upstream packages.
The [existing SWE worker](../scripts/swebench_smoke.py) and
[proxy controls](proxy-benchmarking.md) remain the owners of prepared-image
catalogs, native adapters, trusted sidecars and receipt accounting.

Live commands below are **operator instructions, not authorization**. Use a
disposable isolated Linux worker with Docker, approved model credentials in its
trusted host environment, explicit instance selection and budget approval. Do
not run them on the constrained development host. Preparation may fetch public
artifacts or run gold tests, but never calls a model. Measured slots never build
or pull missing images. A missing runtime is a failed preflight, not readiness.

## Shared contract (schema_version 1)

A JSON object contains:

- `benchmark`: `swebench` or `slopcodebench`.
- `evidence_kind`: `measured-benchmark` for real runs; `synthetic-fixture` only
  for explicitly owned fixtures. Never relabel fixture output as a benchmark.
- `source_commit`, `runner_commit`, `dataset_commit`: full lowercase 40-hex
  immutable revisions. SWE's runner is the Carry adapter source revision and
  its dataset revision is `scripts/swebench_smoke.py:DATASET_REVISION`.
- `repetitions`: positive integer, at most 100.
- `selection`: ordered objects with `id` and ordered unique `checkpoints`.
  SWE checkpoints must be exactly `["final"]`; SCB must include the complete
  official problem checkpoint order (not a cherry-picked subset).
- `settings`: `codex_version`, `codex_sha256`, `prompt_sha256`,
  `environment_digest`, `harness_digest`, `gateway_digest`, `carry_digest`,
  `model`, `reasoning`, `auth_mode`, `native_config`, `timeout_seconds`,
  `retries`, `concurrency`. Digests are `sha256:` plus 64 lowercase hex digits;
  file hashes omit the prefix. Only scoped `api-key` transport is supported;
  subscription login is not silently treated as API billing. Native config is
  `{}` in this initial adapter, so unsupported knobs cannot be ignored.
- `proxy`: optional frozen existing `proxy_benchmark.validate_config` controls;
  `CARRY_PROXY_MODE` is prohibited here because the paired planner owns mode.

Both arms use the same source, client/version/hash, model, reasoning, native
compaction configuration, task/checkpoint sequence, environment, timeout,
retry policy and concurrency. SWE runs serially with zero outer retries. SCB
runs serially with zero to three official native retries. Every task/arm/repeat
has an independent namespace, workspace, gateway and accounting owner. Execution
is serial and deterministic direct-then-compact, so time/order effects are not
randomized away; use repetitions and interpret real results accordingly.

## SWE-bench preparation and execution

Install the pinned `swebench==4.1.0` evaluator in a disposable Python 3.12 venv.
Use existing preparation/catalog workflows to publish and qualify task images
and the prepared native Codex harness. The paired adapter **reuses** the existing
catalog resolver: recipe/cache-key/readiness checks, immutable agent image,
official evaluator alias and prepared-harness export are not reimplemented.

Create a JSON config with the existing worker's `TASK_IMAGE_CATALOG`,
`TASK_IMAGE_REPOSITORY`, `PREPARED_HARNESS_IMAGES`, `PREPARED_HARNESS_IMAGE`,
`CODEX_VERSION`, absolute `SOURCE_ROOT`, immutable `BASE_IMAGE` (gateway),
`CARRY_IMAGE` and associated preparation controls. The catalog reference must
have an immutable OCI digest; `settings.environment_digest` binds that digest,
while `harness_digest` is the resolved harness config ID. See the existing
worker for required catalog credentials and namespaces. Do not put provider
credentials in JSON files or artifacts.

Bind `prompt_sha256` to
`benchmark_comparison.fingerprint([[record["instance_id"], swebench_smoke.task_prompt(record)], ...])`
in the contract's canonical selected-record order. The canonical records are
loaded from the pinned official dataset, not user-edited public task JSON.
Bind `codex_sha256` to the native client's resolved launcher bytes in the
prepared harness (`readlink -f /opt/swebench-harness/bin/codex`); the harness
image digest also binds the packaged native binary and dependencies.

```sh
python scripts/swebench_comparison.py --contract /absolute/swe-contract.json \
  --prepare-runtime --config /absolute/worker-config.json \
  --output /absolute/new-swe-preparation
```

Preparation resolves/pulls qualified images and exports the harness, then
writes `prepared.json`; it never builds missing images or dispatches Codex.
The manifest contains `source_root`, `canonical_dataset`, `config`,
`harness_bundle`, `harness_bundle_sha256`, `gateway_image`, `carry_image`,
`evaluation_timeout_seconds` and `tasks` (the existing resolver's full results).
Retain it with the contract and catalog provenance; it is trusted operator
input, not an untrusted agent artifact.

After independent readiness and spend approval:

```sh
python scripts/swebench_comparison.py --contract /absolute/swe-contract.json \
  --prepared /absolute/new-swe-preparation/prepared.json --run --allow-paid \
  --budget-usd 10 --output /absolute/new-swe-paired-run
```

This invokes the existing native Codex adapter and isolated worker once per
slot, exports its patch and trusted receipt events, and uses the pinned official
SWE evaluator and existing parser compatibility shim. The paired evaluator
spawn boundary requires the prepared alias to still match its config ID,
disables network, and prohibits build/pull fallback. Provider environment
variables are removed from the evaluator process. Agent and grader remain
separate; gold/test patches and provider credentials are not mounted into the
agent. Eval artifacts and unresolved/infrastructure outcomes remain retained.

## Official SlopCodeBench preparation and execution

Pins live in [upstream.json](../benchmarks/slopcodebench/upstream.json):
runner `SprocketLab/slop-code-bench@af5a9cbc311605b5cceb80200ca9832bdff2d7b1`,
problems `gabeorlanski/scb-problems@9cd9ca3a51c3d3e2a99d2488a25baf73a2204451`.
Install the runner using its committed `uv.lock` and supported Python 3.12;
CI's standalone report component also uses 3.12 and Pydantic 2.11.7. Do not use
a newer inherited Python with an unsupported old Pydantic native extension.

Prepare a clean checkout of each pinned source, the exact upstream problem
trees (including tests/gold/assets), an upstream-compatible prompt template,
Docker environment YAML, and already-built immutable agent/evaluator/gateway/
Carry images. The evaluator image must include the official pinned pytest/uv
requirements in `/opt/scb-uv-cache`, so evaluation works offline. This adapter
does not run upstream's mutable catalog bootstrap or build-on-miss CLI.
`settings.scb_pass_policy` is one of the pinned official `PassPolicy` values;
freeze it before looking at model results (for example `any-case`).

SCB `prepared.json` has `source_root`, `upstream_root`, `problems_root`, `prompt`,
`environment`, `agent_image`, `evaluator_image`, `gateway_image`, `carry_image`
and `tasks`. Each selected task maps to `definition_sha256` (computed by
`slopcodebench_runtime.tree_digest` over its complete directory) and an absolute
`readiness` receipt path. Hash the prompt file into `prompt_sha256`; bind
agent/evaluator images to `harness_digest`/`environment_digest` respectively.
The environment must be Docker, with no extra host mounts, exposed ports or
inherited host environment. Native version/hash are checked inside the pinned
agent image. Images must exist locally before either command.

```sh
python scripts/slopcodebench.py --contract /absolute/scb-contract.json \
  --prepared /absolute/scb-prepared.json --prepare-readiness
python scripts/slopcodebench.py --contract /absolute/scb-contract.json \
  --prepared /absolute/scb-prepared.json --run --allow-paid \
  --budget-usd 10 --output /absolute/new-scb-paired-run
```

The first command runs the **official gold evaluator** on all selected
checkpoints, writes image/source/environment/definition-bound readiness receipts,
and makes zero model calls. The second accepts qualified prepared inputs and
explicit consent; it does not unconditionally refuse execution.

Execution uses the actual official `AgentRunner`, `CodexAgent`, streaming
runtime and checkpoint scorer, with a narrow protected runtime factory instead
of a copied problem loop or new scorer. Upstream preserves workspace and HOME
within one problem, but starts a **fresh native `codex exec` per checkpoint**.
In the default `official` mode, only retry uses `exec resume --last`.
A selection can set `"session_mode": "continuous"` to retain one conversation
per arm. The Codex variant resumes an exact thread UUID. With `"harness": "pi"`,
both arms use Pi 0.84.2's ordinary OpenAI Responses adapter and reopen an exact
native session file. No Codex login or CLI participates in the Pi variant.
Both variants start each arm and repetition with a fresh workspace, home, and
gateway. Checkpoint prompts, order, evaluator, and deadlines stay unchanged;
gateway receipts are still attributed to individual checkpoints. Gold/evaluation
containers have no network or provider credentials; solving containers see only
scoped gateway tokens and an internal gateway network. Cleanup fails closed.
The offline `--score-root` plus `--official-report-module` path is inspection
only, never evidence that tests or models were executed by that command.

## Manual hosted official SCB lane

[`run-slopcodebench.yml`](../.github/workflows/run-slopcodebench.yml) is a
**manual-only workflow**. Use its registered workflow with an explicit candidate
ref, then verify the accepted run's exact head and normal protected Environment
admission. Branch dispatch does not inherently require merging first; resolve an
actual registration rejection rather than assuming one. Registration does not
authorize paid execution or merging.

- Default `execute_paid: false` builds this source's portable Carry, installs the
  pinned runner via `uv sync --frozen --no-dev`, builds the selected native
  client (Codex **0.147.0** by default) and evaluator images, and invokes
  the existing `--prepare-readiness` CLI. It does
  not receive a provider key. All selected gold checkpoints must actually
  execute tests and pass all tested cases; collection/skips alone cannot qualify.
- The committed [selection](../benchmarks/slopcodebench/luna-cfgpipe.json) is the
  original pre-outcome study selection, copied unchanged: full `cfgpipe`, six
  checkpoints, twelve checkpoint/arm outcomes, Luna/medium primary and Luna/low
  reviewer. Both arms consume one generated contract and the same inspected image
  config IDs. The [Responses pilot selection](../benchmarks/slopcodebench/sol-circuit-eval-responses.json)
  freezes all eight `circuit_eval` checkpoints with Sol/medium primary in both
  Pi arms and Luna/low reviewer on Carry. Use `repetitions: '3'` for three
  pairs (48 checkpoint outcomes). This is a matched Pi comparison with official
  grading, not the stock SCB Codex trajectory or a repeat of the Codex pilot.
- The helper loads **the pinned CLI `RunConfig` defaults**, official prompt and
  environment, official Codex checkpoint timeout (7200 seconds), and official
  pytest dependency list plus task additions. At this pin the default progression
  policy is `ANY` (`any`, always advance), **not** all-tests correctness. The
  runner also specifically bypasses failed-test early stopping for `ANY_CASE`;
  that policy's meaning is at least one passing case, not an all-tests score.
  New real contracts freeze `scb_correctness_policy: all-cases` independently;
  official reports expose `progression_passed` separately from `resolved`.
  Old contracts without that field retain their selected policy's scoring.
- Images contain public tools/dependencies and the exact built Carry only. The
  helper warms `/opt/scb-uv-cache` with the official `uvx --with=... pytest` command.
  Agent images never include the problem tree/tests/gold. The protected adapter
  still owns provider isolation, fresh per-arm workspace/HOME, native checkpoint
  execution, offline evaluation and exact resource cleanup. No model/turn/output
  cap has been added.
- Only explicit `execute_paid: true`, after successful gold preparation, exposes
  the existing **`swe-bench` Environment `OPENAI_API_KEY`** to the trusted execution
  step. Do not replace that secret or put it in a manifest/image/artifact.
  New real contracts opt into `budget_policy: between-slot-soft`: the ordinary
  combined stop threshold and unknown-cost/failure stops, **not a hard cap or
  escrow**. Existing shared-escrow contracts/defaults are unchanged. A native
  six-checkpoint problem is one dispatch slot; costs can exceed the threshold
  during either problem-arm. There are zero outer/native retries in this study.
- An always-upload step retains preparation failures, gold reports, the frozen
  contract/prepared manifest and all produced native outcomes. A separate
  no-secret terminal gate rejects missing/duplicate/unknown, evaluator-error or
  unpriced comparisons. Unresolved-but-officially-evaluated outcomes are valid
  scores, not grounds for selective retry.

**Qualification still required:** local process-boundary tests are not real
Docker, native-client, full-runner import, offline dependency, gold, protected
Environment or Actions proof. First dispatch preparation-only and inspect all six
actual gold reports and image/native provenance. A separately authorized paid
dispatch prepares fresh images/readiness before either model-bearing arm. A
successful dispatch alone establishes neither gold readiness nor a benchmark result.

The hosted job has GitHub's 360-minute ceiling. This does **not** fit the
worst-case paired 7200-second checkpoint timeouts plus setup/evaluation. A slow
attempt may be cancelled with incomplete evidence; it must not be presented as a
complete comparison or selectively retried. This minimal path retains native
limits rather than silently shortening trajectories. If the real task approaches
that ceiling, the parent must choose a separately reviewed remote execution
arrangement before spending again. Cancellation can also preempt final receipts;
`always()` upload is best-effort, not a cleanup/spend guarantee.

## Outputs, accounting and limits

Both execution commands create a new exclusive output directory with the
frozen `plan.json`, slot artifacts, `records.jsonl` and shared `report.json`.
The denominator is fixed to selected task/checkpoint/arm/repetition slots;
failures and undispatched slots remain present. Missing or duplicate records
cannot inflate quality. Official resolved outcomes and SCB static quality
artifacts stay separate from timing and accounting.

Trusted native primary **and reviewer/shadow/retry** events feed the existing
`proxy_benchmark` accounting owner and model catalog. Missing/unpriced usage is
null/incomplete with a known lower bound, never silently zero. API-equivalent
estimated cost is not an observed subscription invoice. Native billing classes
(cache reads/writes, uncached input, output) and latency are retained. Setup,
agent, evaluation and end-to-end wall times are separate fields; overlapping
checkpoint timings must not be summed as a faster wall-time claim. Shared
paired deltas compare compact minus direct and qualify unknown scores,
infrastructure failures, changed quality and unproven rewrites.

`--budget-usd` is a **between-slot stop threshold, not a hard provider spending
cap**. An in-flight task/retry can exceed it. Unknown spend or evaluator failure
halts further dispatch while retaining fixed-denominator not-run records. Also
apply provider-side limits, per-task timeouts, explicit selection and operator
approval; this source change does not authorize paid runs or provision workers.
