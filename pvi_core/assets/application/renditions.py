"""Recoverable rendition preparation through assets and jobs public seams."""

from pvi_core.kernel.rendition_jobs import BACKFILL_VERSION, VERSION, compatible_recipe, validate_payload
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError


class RenditionPreparation:
    def __init__(self, store, assets, jobs, selections):
        self.store, self.assets, self.jobs, self.selections = store, assets, jobs, selections

    def prepare(self, tx, item, sha, name):
        self.assets.navigation_file(tx, item, sha)
        recipe = self.assets.rendition_recipe(name)
        meta = self.assets.rendition_metadata(sha, name)
        payload = {
            "payload_version": 1,
            "input_version": VERSION,
            "store_id": self.store.local_user(tx),
            "asset_id": item["asset_id"],
            "asset_sha256": sha,
            "file": {
                k: item[k] for k in ("asset_id", "file_id", "file_revision", "library_id", "library_revision")
            },
            "recipe_id": name,
            "recipe": recipe,
            "recipe_hash": checksum(recipe),
        }
        validate_payload(payload)
        job = self.jobs.submit_rendition(tx, payload)
        return 202, {"outcome": "QUEUED", "job_id": job["job_id"], "rendition": meta}

    def validate(self, tx, payload):
        validate_payload(payload)
        require(payload["store_id"] == self.store.local_user(tx), "RENDITION_TASK_INVALID")
        require(
            compatible_recipe(payload["recipe"], self.assets.rendition_recipe(payload["recipe_id"])),
            "RENDITION_REPREPARE_REQUIRED",
        )
        return self.assets.navigation_file(tx, payload["file"], payload["asset_sha256"])

    def prepare_backfill(self, tx, identity, expected_revision, expected_checksum, name):
        view = self.selections.get(tx, identity)
        require(
            view["selection_schema_version"] == 1
            and view["state"] == "READY"
            and not view["cancel_requested"],
            "SELECTION_NOT_READY",
        )
        require(
            view["revision"] == expected_revision and view["snapshot_checksum"] == expected_checksum,
            "SELECTION_CHECKSUM_MISMATCH",
        )
        recipe = self.assets.rendition_recipe(name)
        payload = {
            "payload_version": 1,
            "input_version": BACKFILL_VERSION,
            "store_id": self.store.local_user(tx),
            "selection_id": identity,
            "snapshot_checksum": expected_checksum,
            "recipe_id": name,
            "recipe": recipe,
            "recipe_hash": checksum(recipe),
        }
        validate_payload(payload)
        job = self.jobs.submit_rendition(tx, payload)
        return 202, {
            "job_id": job["job_id"],
            "state": job["state"],
            "selection_id": identity,
            "item_count": view["item_count"],
        }

    def backfill_snapshot(self, tx, payload):
        validate_payload(payload)
        require(
            payload["store_id"] == self.store.local_user(tx)
            and compatible_recipe(payload["recipe"], self.assets.rendition_recipe(payload["recipe_id"])),
            "RENDITION_REPREPARE_REQUIRED",
        )
        view = self.selections.get(tx, payload["selection_id"])
        require(
            view["selection_schema_version"] == 1
            and view["snapshot_checksum"] == payload["snapshot_checksum"],
            "SELECTION_CHECKSUM_MISMATCH",
        )
        return self.selections.selection_snapshot(tx, payload["selection_id"])

    def retry(self, tx, previous):
        if previous["payload"].get("input_version") == BACKFILL_VERSION:
            self.backfill_snapshot(tx, previous["payload"])
        else:
            self.validate(tx, previous["payload"])
        return self.jobs.submit_rendition(tx, previous["payload"], previous["job_id"])

    def run(self, job, stopping):
        if job["payload"].get("input_version") == BACKFILL_VERSION:
            return self.run_backfill(job, stopping)
        return self.run_single(job, stopping, job["payload"])

    def run_single(self, job, stopping, payload, finish=True):

        def guard():
            with self.store.read() as tx:
                self.jobs.guard(tx, job["job_id"], job["lease_token"])
                live = self.jobs.get(tx, job["job_id"])
                require(live["payload"] == job["payload"], "RENDITION_TASK_INVALID")
                require(not stopping.is_set() and not live["cancel_requested"], "RENDITION_CANCELLED")
                binding = self.validate(tx, payload)
            # Physical copy identity is checked outside the DB transaction, including
            # the publication boundaries. Never silently substitute another copy.
            self.assets.verify_navigation_source(binding)

        try:
            guard()
            with self.store.read() as tx:
                binding = self.validate(tx, payload)
            with self.assets.navigation_source(binding) as raw:
                guard()
                result = self.assets.generate_rendition(
                    raw, payload["asset_sha256"], payload["recipe_id"], guard, frozen=payload["recipe"]
                )
            guard()
            with self.store.write() as tx:
                live = self.jobs.get(tx, job["job_id"])
                require(not live["cancel_requested"], "RENDITION_CANCELLED")
                self.validate(tx, payload)
                if not finish:
                    return result
                self.jobs.checkpoint(
                    tx,
                    job["job_id"],
                    job["lease_token"],
                    {
                        "stage": "RENDITION",
                        "asset_id": payload["asset_id"],
                        "recipe_id": payload["recipe_id"],
                        "content_hash": result["content_hash"],
                    },
                )
                self.jobs.finish(tx, job["job_id"], job["lease_token"], "SUCCEEDED")
        except Exception as exc:
            if not finish or getattr(exc, "code", None) != "RENDITION_CANCELLED":
                raise
            with self.store.write() as tx:
                self.jobs.finish(tx, job["job_id"], job["lease_token"], "CANCELLED")

    def run_backfill(self, job, stopping):
        payload = job["payload"]
        with self.store.read() as tx:
            snapshot = self.backfill_snapshot(tx, payload)
        succeeded, failed, cancelled = 0, 0, False
        for item in snapshot["items"]:
            target = {
                k: payload[k] for k in ("payload_version", "store_id", "recipe_id", "recipe", "recipe_hash")
            }
            target.update(
                input_version=VERSION,
                asset_id=item["asset_id"],
                asset_sha256=item["sha256"],
                file={
                    k: item[k]
                    for k in ("asset_id", "file_id", "file_revision", "library_id", "library_revision")
                },
            )
            code = None
            try:
                self.run_single(job, stopping, target, finish=False)
                succeeded += 1
            except PVIError as exc:
                if exc.code == "RENDITION_CANCELLED":
                    cancelled = True
                    break
                if exc.code == "LEASE_LOST":
                    raise
                code = exc.code
                failed += 1
            with self.store.write() as tx:
                self.jobs.item(
                    tx,
                    job["job_id"],
                    job["lease_token"],
                    item["asset_id"],
                    "FAILED" if code else "SUCCEEDED",
                    code,
                    item["asset_id"],
                )
                self.jobs.checkpoint(
                    tx,
                    job["job_id"],
                    job["lease_token"],
                    {
                        "stage": "RENDITION",
                        "processed": succeeded + failed,
                        "total": len(snapshot["items"]),
                        "succeeded": succeeded,
                        "failed": failed,
                    },
                )
            if code == "RENDITION_CACHE_FULL":
                break
        with self.store.write() as tx:
            self.backfill_snapshot(tx, payload)
            live = self.jobs.get(tx, job["job_id"])
            state = (
                "CANCELLED"
                if cancelled or live["cancel_requested"] or stopping.is_set()
                else "PARTIAL"
                if failed and succeeded
                else "FAILED"
                if failed
                else "SUCCEEDED"
            )
            self.jobs.finish(tx, job["job_id"], job["lease_token"], state)
