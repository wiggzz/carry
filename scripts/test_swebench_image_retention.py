import datetime as dt
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

from scripts import swebench_image_retention as retention


REPO = "public.ecr.aws/example/carry-swebench-tasks"
ACCOUNT = "123456789012"
NOW = dt.datetime(2026, 12, 2, tzinfo=dt.timezone.utc)
CAT, OLD_CAT, AGENT, EVAL, OLD_TASK, ORPHAN, CHILD, YOUNG, UNKNOWN, UNTAGGED = (
    f"sha256:{char * 64}" for char in "0123456789"
)
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
INDEX = "application/vnd.oci.image.index.v1+json"


def row(digest, tag=None, *, extra=(), days=31, media=MANIFEST):
    return {
        "registryId": ACCOUNT,
        "repositoryName": "carry-swebench-tasks",
        "imageDigest": digest,
        "imageTags": [*([tag] if tag else []), *extra],
        "imagePushedAt": (NOW - dt.timedelta(days=days)).isoformat(),
        "imageManifestMediaType": media,
    }


def tag(family, digest):
    return family + digest.split(":")[1]


def catalog(agent, evaluator):
    return {
        "schema": "carry.swebench-task-catalog.v1",
        "repository": REPO,
        "tasks": {"test": {"agent_digest": f"{REPO}@{agent}",
                           "evaluator_digest": f"{REPO}@{evaluator}"}},
    }


class RetentionTest(unittest.TestCase):
    def setUp(self):
        self.inventory = [
            row(CAT, tag("catalog-", CAT)),
            row(OLD_CAT, tag("catalog-", OLD_CAT)),
            row(AGENT, days=90, media=INDEX),
            row(EVAL, tag("swebench-evaluator-", EVAL)),
            row(OLD_TASK, tag("swebench-ready-", OLD_TASK)),
            row(ORPHAN, tag("swebench-ready-", ORPHAN)),
            row(CHILD, tag("swebench-ready-", CHILD)),
            row(YOUNG, tag("swebench-ready-", YOUNG), days=29),
            row(UNKNOWN, tag("swebench-ready-", UNKNOWN), extra=["release"]),
            row(UNTAGGED),
        ]
        self.catalogs = {CAT: catalog(AGENT, EVAL), OLD_CAT: catalog(OLD_TASK, EVAL)}
        self.indexes = {AGENT: {"schemaVersion": 2, "manifests": [{"digest": CHILD}]}}
        self.configs = {}

    def plan(self, pins=(CAT,)):
        return retention.plan(
            REPO, ACCOUNT, self.inventory, pins, self.catalogs.__getitem__,
            self.indexes.__getitem__, lambda key: self.configs.get(key, {}), now=NOW,
        )

    def test_old_unreachable_only_and_shared_catalogs_expire_in_two_passes(self):
        first = self.plan()
        self.assertEqual([item["digest"] for item in first["delete"]], [OLD_CAT, ORPHAN])
        self.inventory = [item for item in self.inventory if item["imageDigest"] != OLD_CAT]
        second = self.plan()
        self.assertEqual([item["digest"] for item in second["delete"]], [OLD_TASK, ORPHAN])

    def test_pins_and_aliases_preserve_old_catalog_pairs(self):
        self.assertEqual([item["digest"] for item in self.plan((CAT, OLD_CAT))["delete"]], [ORPHAN])
        self.inventory[1]["imageTags"].append("rollback")
        self.assertEqual([item["digest"] for item in self.plan()["delete"]], [ORPHAN])

    def test_protected_catalog_does_not_require_a_tag(self):
        self.inventory[0].pop("imageTags")
        self.assertEqual([item["digest"] for item in self.plan()["delete"]], [OLD_CAT, ORPHAN])

    def test_catalog_whose_tag_moved_still_protects_its_pair(self):
        self.inventory[1].pop("imageTags")
        self.configs[OLD_CAT] = {"config": {"Cmd": ["/catalog.json"]}}
        self.assertEqual([item["digest"] for item in self.plan()["delete"]], [ORPHAN])

    def test_shared_slop_catalog_and_its_image_are_not_swebench_deletion_candidates(self):
        # SlopCodeBench publishes catalog-* images in this same ECR repo. Its
        # immutable image link is in `image`, not a SWE-bench task pair.
        self.catalogs[OLD_CAT] = {"schema": "carry.slop-task-catalog.v1", "image": f"{REPO}@{OLD_TASK}"}
        self.assertEqual([item["digest"] for item in self.plan()["delete"]], [ORPHAN])

    def test_unreadable_shared_catalogs_cannot_produce_a_cleanup_plan(self):
        for payload in (
            {"schema": "carry.unknown-task-catalog.v1", "image": f"{REPO}@{OLD_TASK}"},
            {"schema": "carry.slop-task-catalog.v1", "image": f"{REPO}:latest"},
            {"schema": "carry.slop-task-catalog.v1", "image": f"{REPO}@sha256:{'e' * 64}"},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.catalogs[OLD_CAT] = payload
                self.plan()

    def test_refuses_wrong_repository_and_missing_references(self):
        for payload in ({**self.catalogs[CAT], "repository": "elsewhere"}, catalog(AGENT, "sha256:" + "e" * 64)):
            with self.subTest(payload=payload):
                self.catalogs[CAT] = payload
                with self.assertRaises(ValueError):
                    self.plan()
        with self.assertRaises(ValueError):
            self.plan(())

    def test_index_child_missing_or_bad_fails_closed(self):
        self.indexes[AGENT]["manifests"] = [{"digest": "sha256:" + "e" * 64}]
        with self.assertRaises(ValueError):
            self.plan()

    def test_hash_stable_on_inventory_order_but_changes_on_tag_drift(self):
        first = retention.plan_hash(self.plan())
        self.inventory.reverse()
        self.assertEqual(retention.plan_hash(self.plan()), first)
        self.inventory[-1]["imageTags"].append("release")
        self.assertNotEqual(retention.plan_hash(self.plan()), first)

    def test_approval_compares_plan_before_attempting_a_delete(self):
        plan = self.plan()
        mutation = Mock()
        with self.assertRaises(ValueError):
            retention.apply(plan, "0" * 64, mutation, Mock())
        mutation.assert_not_called()
        verify = Mock(return_value={CAT, AGENT, EVAL, CHILD, OLD_TASK, YOUNG, UNKNOWN, UNTAGGED})
        retention.apply(plan, retention.plan_hash(plan), mutation, verify)
        self.assertEqual([args.args[0] for args in mutation.call_args_list], [[OLD_CAT, ORPHAN]])
        verify.assert_called_once()

    def test_delete_verifies_preserved_and_expired_digests(self):
        plan = self.plan()
        for inventory in ({CAT}, {item["imageDigest"] for item in self.inventory}):
            with self.subTest(inventory=inventory), self.assertRaises(RuntimeError):
                retention.apply(plan, retention.plan_hash(plan), Mock(), lambda: inventory)

    def test_delete_batches_at_most_one_hundred_and_requires_full_receipt(self):
        digests = [f"sha256:{value:064x}" for value in range(101)]
        def run(args):
            image_ids = json.loads(args[args.index("--image-ids") + 1])
            self.assertLessEqual(len(image_ids), 100)
            return {"imageIds": image_ids, "failures": []}

        execute = Mock(side_effect=run)
        registry = retention.Ecr(ACCOUNT, execute)
        registry.delete(digests[:100])
        registry.delete(digests[100:])
        self.assertEqual(execute.call_count, 2)
        execute.side_effect = None
        execute.return_value = {"imageIds": [], "failures": [{"failureCode": "ImageNotFound"}]}
        with self.assertRaises(RuntimeError):
            registry.delete(digests[:1])

    def test_cli_preview_and_approved_apply(self):
        live = [row(CAT, tag("catalog-", CAT), days=4000), row(AGENT, days=4000),
                row(EVAL, days=4000), row(ORPHAN, tag("swebench-ready-", ORPHAN), days=4000)]
        mutations = []
        busy = False
        disabled = True
        workers = False
        drift = False
        reads = 0
        throttled = {"inspect": 1, "pull": 1}
        registry_calls = []
        registry_error = "unexpected status: 429 Too Many Requests"

        def run(args, **kwargs):
            nonlocal reads
            operation = ("inspect" if args[:4] == ["docker", "buildx", "imagetools", "inspect"]
                         else "pull" if args[:2] == ["docker", "pull"] else None)
            if operation:
                self.assertTrue(kwargs["check"])
                self.assertEqual(kwargs.get("timeout"), 120 if operation == "inspect" else None)
                registry_calls.append(operation)
                if throttled[operation]:
                    throttled[operation] -= 1
                    raise subprocess.CalledProcessError(1, args, stderr=registry_error)
            result = {}
            if args[:3] == ["aws", "sts", "get-caller-identity"]:
                result = {"Account": ACCOUNT}
            elif args[:3] == ["aws", "ecr-public", "describe-images"]:
                reads += 1
                result = {"imageDetails": live if not drift or reads % 2 else live[:-1]}
            elif args[:3] == ["aws", "ecr-public", "batch-delete-image"]:
                self.assertEqual(args[args.index("--registry-id") + 1], ACCOUNT)
                self.assertEqual(args[args.index("--repository-name") + 1], "carry-swebench-tasks")
                ids = json.loads(args[args.index("--image-ids") + 1])
                mutations.extend(item["imageDigest"] for item in ids)
                live[:] = [item for item in live if item["imageDigest"] not in mutations]
                result = {"imageIds": ids, "failures": []}
            elif args[:3] == ["aws", "ec2", "describe-instances"]:
                self.assertEqual(args[args.index("--region") + 1], "us-west-2")
                result = {"Reservations": [{}] if workers else []}
            elif args[:2] == ["gh", "api"]:
                if args[2].endswith("/run-swebench.yml"):
                    result = {"state": "disabled_manually" if disabled else "active"}
                else:
                    result = {"total_count": 1, "workflow_runs": [{}]} if busy else {
                        "total_count": 0, "workflow_runs": [],
                    }
            elif args[:4] == ["docker", "buildx", "imagetools", "inspect"]:
                self.assertEqual(args[4:6], ["--format", "{{json .Image}}"])
                result = {"config": {"Cmd": ["python"]}}
            elif args[:2] == ["docker", "pull"]:
                self.assertEqual(args[2], f"{REPO}@{CAT}")
            elif args[:2] == ["docker", "cp"]:
                Path(args[-1]).write_text(json.dumps(catalog(AGENT, EVAL)))
            else:
                self.assertIn(args[:2], (["docker", "create"], ["docker", "rm"]))
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(result))

        clock = 0.0

        def sleep(seconds):
            nonlocal clock
            clock += seconds

        with (TemporaryDirectory() as directory, patch.object(subprocess, "run", side_effect=run),
              patch.object(time, "monotonic", side_effect=lambda: clock),
              patch.object(time, "sleep", side_effect=sleep) as wait,
              patch.dict("os.environ", {"GITHUB_REPOSITORY": "wiggzz/carry", "BENCHMARK_AWS_REGION": "us-west-2"},
                         clear=True)):
            path = Path(directory) / "plan.json"
            args = ["retention", "--repository", REPO, "--retain-catalogs", CAT, "--report", str(path)]
            with patch("sys.argv", args):
                retention.main()
            report = json.loads(path.read_text())
            self.assertEqual([item["digest"] for item in report["delete"]], [ORPHAN])
            self.assertNotIn("account", report)
            self.assertEqual(mutations, [])
            self.assertEqual(registry_calls, ["inspect"] * 3 + ["pull"] * 2)
            self.assertEqual([call.args[0] for call in wait.call_args_list], [5, 2, 2, 5])
            with patch("sys.argv", args + ["--approved-plan", report["plan_sha256"]]):
                disabled = False
                with self.assertRaisesRegex(RuntimeError, "disable Run SWE-bench"):
                    retention.main()
                disabled = True
                busy = True
                with self.assertRaisesRegex(RuntimeError, "has queued runs"):
                    retention.main()
                busy = False
                workers = True
                with self.assertRaisesRegex(RuntimeError, "workers still exist"):
                    retention.main()
                workers = False
                drift, reads = True, 0
                with self.assertRaisesRegex(RuntimeError, "inventory changed"):
                    retention.main()
                self.assertEqual(mutations, [])
                drift = False
                path.unlink()
                for operation, failure, attempts in (
                    ("inspect", registry_error, 5),
                    ("inspect", "GET /v2/toomanyrequests/image: 403 Forbidden", 1),
                    ("pull", "Error response from daemon: toomanyrequests: Rate exceeded", 5),
                ):
                    with self.subTest(failure=failure):
                        registry_error = failure
                        throttled[operation] = 10
                        registry_calls.clear()
                        wait.reset_mock()
                        with self.assertRaises(subprocess.CalledProcessError):
                            retention.main()
                        self.assertEqual(registry_calls.count(operation), attempts)
                        self.assertEqual([call.args[0] for call in wait.call_args_list],
                                         ([2, 2] if operation == "pull" else [])
                                         + ([5, 10, 20, 40] if attempts == 5 else []))
                        self.assertEqual(mutations, [])
                        self.assertFalse(path.exists())
                        throttled[operation] = 0
                retention.main()
                self.assertEqual(mutations, [ORPHAN])

    def test_inventory_follows_service_pages_and_rejects_loops(self):
        run = Mock(side_effect=[{"imageDetails": self.inventory[:2], "nextToken": "opaque"},
                                {"imageDetails": self.inventory[2:]}])
        self.assertEqual(retention.Ecr(ACCOUNT, run).inventory(), self.inventory)
        second = run.call_args.args[0]
        self.assertEqual(second[second.index("--next-token") + 1], "opaque")
        run.side_effect = None
        run.return_value = {"imageDetails": [], "nextToken": "opaque"}
        with self.assertRaises(ValueError):
            retention.Ecr(ACCOUNT, run).inventory()
