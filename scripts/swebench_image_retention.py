"""Plan and apply repository-scoped retention for Carry's ECR Public cache."""

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from scripts.swebench_smoke import load_task_catalog_image

REPOSITORY = "carry-swebench-tasks"
GRACE_DAYS = 30
CATALOG_TAG = re.compile(r"catalog-[0-9a-f]{64}")
MANAGED_TAG = re.compile(r"(?:catalog|swebench-ready|swebench-evaluator)-[0-9a-f]{64}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
INDEX_TYPES = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}
IMAGE_TYPES = {
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
}


def digest(value):
    if not isinstance(value, str) or DIGEST.fullmatch(value) is None:
        raise ValueError("expected a sha256 image digest")
    return value


def catalog_image_digest(reference, repository):
    prefix = repository + "@"
    if not isinstance(reference, str) or not reference.startswith(prefix):
        raise ValueError("catalog image must pin this repository by digest")
    return digest(reference.removeprefix(prefix))


def catalog_images(payload, repository):
    if (payload.get("schema") != "carry.swebench-task-catalog.v1"
            or payload.get("repository") != repository):
        raise ValueError("unexpected task catalog schema or repository")
    tasks = payload.get("tasks")
    if not isinstance(tasks, dict) or not tasks:
        raise ValueError("task catalog must contain tasks")
    for task in tasks.values():
        for key in ("agent_digest", "evaluator_digest"):
            yield catalog_image_digest(task[key], repository)


def plan(repository, account, inventory, pins, load_catalog, load_index, load_config, *, now):
    if not re.fullmatch(rf"public\.ecr\.aws/[a-z0-9-]+/{REPOSITORY}", repository):
        raise ValueError("expected the Carry SWE-bench public repository URI")
    if not re.fullmatch(r"[0-9]{12}", account):
        raise ValueError("expected the cleanup role's AWS account ID")
    indexed = {}
    for image in inventory:
        identity = digest(image["imageDigest"])
        if (image["registryId"] != account or image["repositoryName"] != REPOSITORY
                or identity in indexed):
            raise ValueError("inventory scope or digest uniqueness check failed")
        # Untagged images can be reported without an imageTags member.
        tags = image.get("imageTags", [])
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise ValueError("invalid image tags")
        pushed = dt.datetime.fromisoformat(image["imagePushedAt"].replace("Z", "+00:00"))
        media_type = image["imageManifestMediaType"]
        if pushed.tzinfo is None or media_type not in INDEX_TYPES | IMAGE_TYPES:
            raise ValueError(f"cannot classify image {identity}")
        indexed[identity] = {
            "digest": identity,
            "tags": sorted(tags),
            "pushed_at": pushed.astimezone(dt.timezone.utc).isoformat(),
            "media_type": media_type,
        }

    pins = {digest(pin) for pin in pins}
    if not pins or not pins <= indexed.keys():
        raise ValueError("configure at least one existing catalog digest to retain")
    catalogs = pins | {key for key, image in indexed.items()
                       if any(CATALOG_TAG.fullmatch(tag) for tag in image["tags"])}
    for key, image in sorted(indexed.items()):
        tags = image["tags"]
        if (key not in catalogs and image["media_type"] in IMAGE_TYPES
                and (not tags or not all(MANAGED_TAG.fullmatch(tag) for tag in tags))):
            # The catalog's scratch-image command survives tag moves. Read only
            # the config for unclassified images, not their filesystem layers.
            if (load_config(key).get("config") or {}).get("Cmd") == ["/catalog.json"]:
                catalogs.add(key)
    referenced = set(pins)
    for key in sorted(catalogs):
        payload = load_catalog(key)
        if payload.get("schema") == "carry.slop-task-catalog.v1":
            # SlopCodeBench uses the same publisher/tag family, but is outside
            # SWE-bench retention. Keep its catalog and its pinned image.
            referenced.update((key, catalog_image_digest(payload.get("image"), repository)))
            continue
        # Even catalogs expiring in this pass protect their images until the
        # next inventory proves the catalog is gone.
        referenced.update(catalog_images(payload, repository))
    for key, image in sorted(indexed.items()):
        if image["media_type"] in INDEX_TYPES:
            index = load_index(key)
            if index.get("schemaVersion") != 2 or not isinstance(index.get("manifests"), list) or not index["manifests"]:
                raise ValueError(f"cannot read image index {key}")
            # Walk every index, including untagged ones and nested indexes, not
            # just the ones kept by a catalog. Delete parents before children.
            referenced.update(digest(child["digest"]) for child in index["manifests"])
    if not referenced <= indexed.keys():
        raise ValueError("catalog or index references images missing from inventory")
    cutoff = now.astimezone(dt.timezone.utc) - dt.timedelta(days=GRACE_DAYS)
    delete, keep = [], []
    for key, image in sorted(indexed.items()):
        tags = image["tags"]
        if (key not in referenced and dt.datetime.fromisoformat(image["pushed_at"]) < cutoff and tags
                and all(MANAGED_TAG.fullmatch(tag) for tag in tags)):
            delete.append(image)
        else:
            keep.append(image)
    return {"repository": repository, "account": account, "grace_days": GRACE_DAYS,
            "pinned_catalogs": sorted(pins), "keep": keep, "delete": delete}


def plan_hash(report):
    return hashlib.sha256(json.dumps(report, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def apply(report, approved, delete, inventory_digests):
    if approved != plan_hash(report):
        raise ValueError("registry inventory or retention plan changed; review a new preview")
    candidates = [image["digest"] for image in report["delete"]]
    for start in range(0, len(candidates), 100):
        delete(candidates[start:start + 100])
    remaining = inventory_digests()
    if set(candidates) & remaining or not {image["digest"] for image in report["keep"]} <= remaining:
        raise RuntimeError("post-delete inventory does not match the approved plan; re-inventory before retrying")


def json_command(args):
    return json.loads(subprocess.run(args, check=True, stdout=subprocess.PIPE, text=True, timeout=120).stdout)


class RegistryReads:
    def __init__(self):
        self.next_read = 0.0

    def run(self, args, **kwargs):
        if args[:2] != ["docker", "pull"] and args[:4] != ["docker", "buildx", "imagetools", "inspect"]:
            return subprocess.run(args, **kwargs)

        # Anonymous ECR Public reads have a low quota. Pace Docker commands
        # and retry only explicit throttling, never apply/delete operations.
        for delay in (5, 10, 20, 40, None):
            if (wait := self.next_read - time.monotonic()) > 0:
                time.sleep(wait)
            self.next_read = time.monotonic() + 2
            try:
                result = subprocess.run(args, **kwargs, stderr=subprocess.PIPE)
            except subprocess.CalledProcessError as error:
                if delay is None or not re.search(r"\b429 Too Many Requests\b|(?:^|\s)toomanyrequests:",
                                                  error.stderr or "", re.IGNORECASE):
                    if error.stderr:
                        print(error.stderr.rstrip(), file=sys.stderr)
                    raise
                print(f"ECR Public throttled a registry read; retrying in {delay}s", flush=True)
                self.next_read = time.monotonic() + delay
            else:
                if result.stderr:
                    print(result.stderr, file=sys.stderr, end="")
                return result


class Ecr:
    def __init__(self, account, execute=json_command):
        self.options = ["--region", "us-east-1", "--output", "json", "--no-cli-pager",
                        "--registry-id", account, "--repository-name", REPOSITORY]
        self.execute = execute

    def inventory(self):
        images, seen, page = [], set(), []
        while True:
            result = self.execute(["aws", "ecr-public", "describe-images", *self.options,
                                   "--no-paginate", "--max-results", "100", *page])
            images.extend(result["imageDetails"])
            token = result.get("nextToken")
            if token is None:
                return images
            if not isinstance(token, str) or not token or token in seen:
                raise ValueError("invalid or repeated ECR inventory page token")
            seen.add(token)
            page = ["--next-token", token]

    def delete(self, digests):
        if not 1 <= len(digests) <= 100:
            raise ValueError("ECR batches must contain 1–100 digests")
        result = self.execute(["aws", "ecr-public", "batch-delete-image", *self.options,
                               "--image-ids", json.dumps([{"imageDigest": digest(d)} for d in digests])])
        deleted = [image["imageDigest"] for image in result["imageIds"]]
        if result["failures"] or sorted(deleted) != sorted(digests):
            raise RuntimeError("ECR returned an incomplete delete receipt; re-inventory before retrying")
        print(f"ECR confirmed deletion of {len(deleted)} digests", flush=True)


def require_idle_benchmarks():
    endpoint = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/workflows/run-swebench.yml"
    if json_command(["gh", "api", endpoint])["state"] != "disabled_manually":
        raise RuntimeError("disable Run SWE-bench in GitHub Actions before applying retention")
    # A zero result is required for every nonterminal Actions run state, so
    # pagination and the search result cap cannot hide a running benchmark.
    for status in ("queued", "in_progress", "requested", "waiting", "pending"):
        result = json_command(["gh", "api", f"{endpoint}/runs?status={status}&per_page=1"])
        if result["total_count"] != 0 or result["workflow_runs"] != []:
            raise RuntimeError(f"SWE-bench workflow has {status} runs; drain them before applying retention")
    workers = json_command([
        "aws", "ec2", "describe-instances", "--region", os.environ["BENCHMARK_AWS_REGION"],
        "--filters", "Name=tag:ManagedBy,Values=carry-swebench", "Name=tag:Purpose,Values=benchmark-worker",
        "Name=instance-state-name,Values=pending,running,stopping,stopped,shutting-down",
        "--output", "json", "--no-cli-pager",
    ])
    if workers["Reservations"] or workers.get("NextToken"):
        raise RuntimeError("SWE-bench EC2 workers still exist; drain them before applying retention")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--retain-catalogs", required=True, help="Space-separated sha256 catalog pins")
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--approved-plan", help="SHA-256 printed by a reviewed preview (otherwise read-only)")
    args = parser.parse_args()
    if args.approved_plan is not None:
        if not re.fullmatch(r"[0-9a-f]{64}", args.approved_plan):
            parser.error("--approved-plan must be a SHA-256 in lowercase hex")
        require_idle_benchmarks()

    identity = json_command(["aws", "sts", "get-caller-identity", "--region", "us-east-1",
                             "--output", "json", "--no-cli-pager"])
    ecr = Ecr(identity["Account"])
    registry = RegistryReads()
    with tempfile.TemporaryDirectory() as directory:
        def catalog(key):
            return load_task_catalog_image(reference=f"{args.repository}@{key}",
                                           repository=args.repository, output=Path(directory), execute=registry.run)

        def inspect(key, *options):
            result = registry.run(["docker", "buildx", "imagetools", "inspect", *options, f"{args.repository}@{key}"],
                                  check=True, stdout=subprocess.PIPE, text=True, timeout=120)
            return json.loads(result.stdout)

        inventory = ecr.inventory()
        report = plan(args.repository, identity["Account"], inventory, args.retain_catalogs.split(),
                      catalog, lambda key: inspect(key, "--raw"),
                      lambda key: inspect(key, "--format", "{{json .Image}}"), now=dt.datetime.now(dt.timezone.utc))
    checksum = plan_hash(report)
    public_report = {key: value for key, value in report.items() if key != "account"}
    args.report.write_text(json.dumps({**public_report, "plan_sha256": checksum}, indent=2) + "\n", encoding="utf-8")
    summary = (f"Keep {len(report['keep'])} digests; {len(report['delete'])} deletion candidates.\n"
               f"Plan SHA-256: `{checksum}`\n")
    print(summary, flush=True)
    if summary_file := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary_file, "a", encoding="utf-8") as stream:
            stream.write(summary)
    if args.approved_plan is not None:
        # Recheck ECR state immediately before deleting for changes during planning.
        observed = ecr.inventory()
        if sorted(observed, key=lambda image: image["imageDigest"]) != sorted(inventory, key=lambda image: image["imageDigest"]):
            raise RuntimeError("ECR inventory changed while preparing the delete; re-run the preview")
        require_idle_benchmarks()
        apply(report, args.approved_plan, ecr.delete,
              lambda: {digest(image["imageDigest"]) for image in ecr.inventory()})
        print(f"Verified deletion of {len(report['delete'])} digests and inventory of all retained digests.")


if __name__ == "__main__":
    main()
