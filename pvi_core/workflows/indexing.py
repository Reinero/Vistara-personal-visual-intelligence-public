from pvi_core.kernel.types import PVIError


class IndexWorkflows:
    def __init__(self, store, assets, jobs, cache, search, desired_encoder, batch_size=4):
        self.store, self.assets, self.jobs, self.cache, self.search = store, assets, jobs, cache, search
        self.desired_encoder, self.batch_size = desired_encoder, batch_size

    def queue(self, tx):
        return self.jobs.submit_index(tx, {"payload_version": 1})

    def run(self, job, stopping, scan_counts=None):
        import psutil

        identity, token = job["job_id"], job["lease_token"]
        counts = dict(scan_counts or job["checkpoint"])
        if scan_counts is not None and stopping.is_set():
            return
        encoder = self.desired_encoder()
        assets, revision = self.search.all_assets()
        if not assets:
            raise PVIError("EMPTY_LIBRARY", "No available images to index", 409)
        if len(assets) * encoder.dimension * 4 * 3 > psutil.virtual_memory().available * 0.7:
            raise PVIError("INDEX_MEMORY_BUDGET", "Exact index exceeds current memory budget", 409)
        vectors = []
        ids = []
        failures = 0
        counts.update(stage="ENCODE", encoded=0, encode_total=len(assets), generation_id=None)
        for offset in range(0, len(assets), self.batch_size):
            with self.store.read() as tx:
                state = self.jobs.guard(tx, identity, token)
            if stopping.is_set() and scan_counts is not None and not state["cancel_requested"]:
                return
            if stopping.is_set() or state["cancel_requested"]:
                with self.store.write() as tx:
                    self.jobs.finish(tx, identity, token, "CANCELLED")
                return
            batch = assets[offset : offset + self.batch_size]
            missing = []
            for asset in batch:
                vector = self.cache.read(asset["asset_id"], encoder.fingerprint)
                if vector is not None:
                    ids.append(asset["asset_id"])
                    vectors.append(vector)
                else:
                    missing.append(asset)
            valid = []
            images = []
            for asset in missing:
                try:
                    raw, _ = self.assets.original(asset["asset_id"])
                    images.append(raw)
                    valid.append(asset)
                except PVIError:
                    failures += 1
            if images:
                encoded = encoder.images(images)
                with self.store.write() as tx:
                    self.jobs.guard(tx, identity, token)
                    for asset, vector in zip(valid, encoded):
                        self.cache.save(tx, asset["asset_id"], encoder, vector)
                        ids.append(asset["asset_id"])
                        vectors.append(vector)
            counts["encoded"] = len(ids)
            counts["encode_failed"] = failures
            with self.store.write() as tx:
                self.jobs.checkpoint(tx, identity, token, counts)
        if scan_counts is not None and stopping.is_set():
            return
        if not ids:
            raise PVIError("NO_VALID_EMBEDDINGS", "No image could be encoded", 409)
        prepared = self.search.prepare_generation(encoder, ids, vectors, revision)
        with self.store.write() as tx:
            state = self.jobs.guard(tx, identity, token)
            if stopping.is_set() and scan_counts is not None and not state["cancel_requested"]:
                return
            if state["cancel_requested"] or stopping.is_set():
                self.jobs.finish(tx, identity, token, "CANCELLED")
                return
            if self.store.revision(tx) != revision:
                raise PVIError("SNAPSHOT_CHANGED", "Library changed; rebuild against a new snapshot", 409)
            if not ids:
                raise PVIError("NO_VALID_EMBEDDINGS", "No image could be encoded", 409)
            counts["stage"] = "INDEX"
            generation = self.search.commit_generation(tx, prepared)
            counts.update(generation_id=generation, index_state="READY", stage="INDEX")
            self.jobs.checkpoint(tx, identity, token, counts)
            self.jobs.finish(
                tx, identity, token, "PARTIAL" if failures or counts.get("failed", 0) else "SUCCEEDED"
            )
