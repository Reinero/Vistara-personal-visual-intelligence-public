import hashlib
import json
import os
from pathlib import Path
from threading import RLock

from pvi_core.kernel.types import PVIError, uid


class SearchService:
    def retrieval_candidates(self, tx):
        return [self.candidate(tx, r["generation_id"]) for r in self.indexes.list(tx)]

    def candidate(self, tx, identity):
        row = self.indexes.get(tx, identity)
        return {
            "display_name": Path(row["model_path"]).name,
            "candidate_id": identity,
            "encoder_fingerprint": row["encoder_fingerprint"],
            "manifest_checksum": row["manifest_checksum"],
            "search_version": "exact-cosine-v1",
            "asset_count": row["asset_count"],
            "created_at": row["created_at"],
            "available": self.enabled and row["state"] == "READY",
            "reason_code": None if self.enabled else "ENCODER_NOT_READY",
        }

    def verify_candidate(self, candidate):
        if not self.enabled:
            raise PVIError("ENCODER_NOT_READY", "视觉编码器未启用", 503)
        with self.store.read() as tx:
            current = self.candidate(tx, candidate["candidate_id"])
        if any(
            current[k] != candidate[k]
            for k in ("candidate_id", "encoder_fingerprint", "manifest_checksum", "search_version")
        ):
            raise PVIError("ENCODER_MISMATCH", "候选输入清单已变化", 409)
        self.load(candidate["candidate_id"], force_verify=True)

    def verify_fixed_pool(self, candidate, asset_ids):
        self.verify_candidate(candidate)
        manifest, _, _ = self.load(candidate["candidate_id"])
        if not set(asset_ids) <= set(manifest["asset_ids"]):
            raise PVIError("INDEX_POOL_MISMATCH", "候选索引没有完整覆盖冻结图片池", 409)

    def rank_fixed(self, candidate, asset_ids, text_value):
        """Rank exactly the immutable evaluation pool; never activates an index."""
        import numpy as np

        if not self.enabled:
            raise PVIError("ENCODER_NOT_READY", "视觉编码器未启用", 503)
        identity = candidate["candidate_id"]
        manifest, vectors, row = self.load(identity)
        if (
            row["manifest_checksum"] != candidate["manifest_checksum"]
            or manifest["encoder_fingerprint"] != candidate["encoder_fingerprint"]
        ):
            raise PVIError("ENCODER_MISMATCH", "候选清单与当前工件不一致", 409)
        positions = {aid: i for i, aid in enumerate(manifest["asset_ids"])}
        if not set(asset_ids) <= positions.keys():
            raise PVIError("INDEX_POOL_MISMATCH", "候选索引没有完整覆盖冻结图片池", 409)
        encoder = self.factory(row["model_path"])
        if (
            encoder.fingerprint != candidate["encoder_fingerprint"]
            or encoder.dimension != manifest["dimension"]
        ):
            raise PVIError("ENCODER_MISMATCH", "候选模型与索引不一致", 409)
        query, truncated = encoder.text(text_value)
        scores = vectors[[positions[a] for a in asset_ids]] @ query
        if not np.isfinite(scores).all():
            raise PVIError("INVALID_EMBEDDING", "候选返回非有限分数", 503)
        ranked = sorted(zip(asset_ids, scores), key=lambda pair: (-float(pair[1]), pair[0]))
        return {"asset_ids": [a for a, _ in ranked], "warnings": ["QUERY_TRUNCATED"] if truncated else []}

    def __init__(self, store, assets, indexes, encoder_factory, data_dir, enabled=False):
        self.store, self.assets, self.indexes, self.factory = store, assets, indexes, encoder_factory
        self.root, self.enabled = data_dir / "indexes", enabled
        self._loaded = {}
        self._lock = RLock()
        self._runtime_error = None

    def status(self):
        with self.store.read() as tx:
            active = self.store.active(tx)
            capability_revision = self.store.revision(tx, "capability")
        failure = self._runtime_error
        error = failure[1] if failure and failure[0] == active["artifact_id"] else None
        return {
            "available": self.enabled and active["artifact_id"] is not None and error is None,
            "generation_id": active["artifact_id"],
            "index_revision": active["revision"],
            "capability_revision": capability_revision,
            "reason_code": error
            or (
                None
                if self.enabled and active["artifact_id"]
                else "INDEX_NOT_READY"
                if self.enabled
                else "ENCODER_NOT_READY"
            ),
        }

    def all_assets(self, include_hidden=True, library_ids=None):
        rows = []
        cursor = None
        with self.store.read() as tx:
            revision = self.store.revision(tx)
            while True:
                page = self.assets.list_assets(
                    tx, library_ids or [], include_hidden, "imported_asc", cursor, 10000
                )
                rows.extend(page["items"])
                cursor = page["next_cursor"]
                if not cursor:
                    break
        return rows, revision

    def prepare_generation(self, encoder, ids, vectors, catalog_revision):
        import numpy as np

        identity = uid()
        directory = self.root / identity
        directory.mkdir(parents=True)
        matrix = np.asarray(vectors, dtype=np.float32)
        if (
            matrix.shape != (len(ids), encoder.dimension)
            or len(set(ids)) != len(ids)
            or not np.isfinite(matrix).all()
        ):
            raise PVIError("INDEX_INVALID", "Index vectors/IDs failed validation", 409)
        if len(ids) and not np.allclose(np.linalg.norm(matrix, axis=1), 1, atol=0.001):
            raise PVIError("INDEX_INVALID", "Index vectors must be normalized", 409)
        path = directory / "vectors.npy"
        with path.open("wb") as f:
            np.save(f, matrix, allow_pickle=False)
            f.flush()
            os.fsync(f.fileno())
        manifest = {
            "format_version": 1,
            "generation_id": identity,
            "encoder_fingerprint": encoder.fingerprint,
            "dimension": encoder.dimension,
            "asset_ids": ids,
            "catalog_revision": catalog_revision,
            "vectors_checksum": hashlib.sha256(path.read_bytes()).hexdigest(),
            "experimental": True,
        }
        raw = json.dumps(manifest, sort_keys=True).encode()
        with (directory / "manifest.json").open("wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        return manifest, f"{identity}/manifest.json", hashlib.sha256(raw).hexdigest(), encoder.model_path

    def commit_generation(self, tx, prepared):
        manifest, ref, checksum, model_path = prepared
        self.indexes.register(tx, manifest, ref, checksum, model_path)
        return manifest["generation_id"]

    def load(self, identity, force_verify=False):
        import numpy as np

        with self._lock:
            if identity in self._loaded and not force_verify:
                return self._loaded[identity]
            with self.store.read() as tx:
                row = self.indexes.get(tx, identity)
            path = (self.root / row["manifest_ref"]).resolve()
            if not path.is_relative_to(self.root.resolve()):
                raise PVIError("INDEX_INVALID", "Unsafe index path", 503)
            try:
                raw = path.read_bytes()
                manifest = json.loads(raw)
                if manifest["format_version"] != 1 or manifest["generation_id"] != identity:
                    raise ValueError("Manifest identity/version")
                if hashlib.sha256(raw).hexdigest() != row["manifest_checksum"]:
                    raise ValueError("Manifest checksum")
                vector_path = path.parent / "vectors.npy"
                if hashlib.sha256(vector_path.read_bytes()).hexdigest() != manifest["vectors_checksum"]:
                    raise ValueError("Vector checksum")
                vectors = np.load(vector_path, allow_pickle=False, mmap_mode="r")
                if (
                    vectors.shape != (len(manifest["asset_ids"]), manifest["dimension"])
                    or not np.isfinite(vectors).all()
                ):
                    raise ValueError("Vector shape")
                if len(vectors) and not np.allclose(np.linalg.norm(vectors, axis=1), 1, atol=0.001):
                    raise ValueError("Vector normalization")
                if len(set(manifest["asset_ids"])) != len(manifest["asset_ids"]):
                    raise ValueError("Duplicate ids")
                if manifest["encoder_fingerprint"] != row["encoder_fingerprint"]:
                    raise ValueError("Fingerprint")
            except (OSError, ValueError, KeyError) as exc:
                raise PVIError("INDEX_INVALID", "Index integrity check failed", 503) from exc
            self._loaded = {identity: (manifest, vectors, row)}
            return self._loaded[identity]

    def prepare_activation(self, identity):
        if not self.enabled:
            raise PVIError("ENCODER_NOT_READY", "Enable local vision explicitly", 503)
        manifest, vectors, row = self.load(identity)
        encoder = self.factory(row["model_path"])
        if (
            encoder.fingerprint != manifest["encoder_fingerprint"]
            or encoder.dimension != manifest["dimension"]
        ):
            raise PVIError("ENCODER_MISMATCH", "Model changed since index build", 409)
        encoder.text("test")  # Verify query-side inference before switching the pointer.
        return identity

    def activate(self, identity, expected_revision):
        self.prepare_activation(identity)
        with self.store.write() as tx:
            return self.store.activate(tx, identity, expected_revision)

    def query(
        self,
        text_value=None,
        asset_id=None,
        top_k=20,
        library_ids=None,
        include_hidden=False,
        exclude_self=True,
        allowed_ids=None,
    ):
        identity = self.status()["generation_id"]
        try:
            result = self._query(
                text_value, asset_id, top_k, library_ids, include_hidden, exclude_self, allowed_ids
            )
        except PVIError as exc:
            if exc.status == 503:
                self._set_runtime_error((identity, exc.code))
            raise
        self._set_runtime_error(None)
        result["capability_revision"] = self.status()["capability_revision"]
        return result

    def _set_runtime_error(self, value):
        with self._lock:
            if self._runtime_error != value:
                with self.store.write() as tx:
                    self.store.bump(tx, "capability")
                self._runtime_error = value

    def _query(
        self,
        text_value=None,
        asset_id=None,
        top_k=20,
        library_ids=None,
        include_hidden=False,
        exclude_self=True,
        allowed_ids=None,
    ):
        if not self.enabled:
            raise PVIError("ENCODER_NOT_READY", "Local encoder is disabled", 503)
        for attempt in range(2):
            state = self.status()
            identity = state["generation_id"]
            if not identity:
                raise PVIError("INDEX_NOT_READY", "Build and activate a visual index first", 503)
            manifest, vectors, row = self.load(identity)
            encoder = self.factory(row["model_path"])
            if encoder.fingerprint != manifest["encoder_fingerprint"]:
                raise PVIError("ENCODER_MISMATCH", "Active model fingerprint changed", 503)
            allowed, revision = self.all_assets(include_hidden, library_ids)
            lookup = {a["asset_id"]: a for a in allowed}
            positions = {a: i for i, a in enumerate(manifest["asset_ids"])}
            truncated = False
            if asset_id:
                if asset_id not in lookup:
                    raise PVIError(
                        "ASSET_NOT_AVAILABLE", "Reference image is outside the allowed library scope", 409
                    )
                if asset_id not in positions:
                    raise PVIError("EMBEDDING_NOT_READY", "Reference image is not indexed", 409)
                query = vectors[positions[asset_id]]
            else:
                query, truncated = encoder.text(text_value)
            candidates = [
                i
                for i, a in enumerate(manifest["asset_ids"])
                if a in lookup
                and (allowed_ids is None or a in allowed_ids)
                and not (asset_id == a and exclude_self)
            ]
            # Blocked exact scan avoids allocating a second full index matrix.
            scored = []
            for offset in range(0, len(candidates), 4096):
                block = candidates[offset : offset + 4096]
                scores = vectors[block] @ query
                scored.extend((float(score), manifest["asset_ids"][i]) for i, score in zip(block, scores))
            scored.sort(key=lambda pair: (-pair[0], pair[1]))
            with self.store.read() as tx:
                unchanged = self.store.revision(tx) == revision
            if unchanged:
                break
            if attempt:
                raise PVIError("SNAPSHOT_CHANGED", "Library changed during query; retry", 409)
        results = []
        for rank, (score, aid) in enumerate(scored[:top_k], 1):
            results.append(
                {
                    **lookup[aid],
                    "semantic_score": score,
                    "visual_rank": rank,
                    "tag_rank": None,
                    "fusion_rank": None,
                    "personal_rank": None,
                    "matched_tags": [],
                    "evidence_refs": [],
                    "preference_utility": None,
                    "display_percentile": None,
                    "reference_set_version": None,
                }
            )
        warnings = ["EXPERIMENTAL_ENCODER_UNVALIDATED"] + (["QUERY_TRUNCATED"] if truncated else [])
        return {
            "mode": "similar" if asset_id else "visual",
            "search_version": "exact-cosine-v1",
            "generation_id": identity,
            "encoder_fingerprint": manifest["encoder_fingerprint"],
            "projection_version": None,
            "model_id": None,
            "catalog_revision": revision,
            "taxonomy_revision": None,
            "capability_revision": state["capability_revision"],
            "candidate_count": len(scored),
            "returned_count": len(results),
            "warnings": warnings,
            "results": results,
        }
