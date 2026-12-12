"""Taxonomy-owned immutable format3 chunks and legacy views."""

import hashlib
import json
from bisect import bisect_left
from dataclasses import dataclass
from functools import lru_cache
from threading import Lock

from sqlalchemy import text

from pvi_core.kernel.confirmed_initialization import validate_input
from pvi_core.kernel.source_publication_input import MARKER, read_input
from pvi_core.kernel.tag_types import checked, checksum, require
from pvi_core.kernel.types import PVIError, now, uid
from pvi_core.taxonomy.adapters import source_checkpoints as checkpoints
from pvi_core.taxonomy.source_input_artifact import read_pages, stamp

SOURCE_READ_SEAL = "tag_source_read_seal:"


def stable_chunk(chunk):
    return chunk.get("storage") == "stable-v1"


def chunk_belongs(chunk, publication, index):
    if publication.get("chunk_storage") == "stable-v1":
        return stable_chunk(chunk)
    return not stable_chunk(chunk) and chunk["input_hash"] == publication["input_hash"] and chunk["index"] == index


@dataclass(frozen=True)
class VerifiedSourceChunks:
    input_hash: str
    ids: tuple[str, ...]
    ends: tuple[str, ...]
    integrity: int
    input_revision: int
    input_artifact: str | None = None
    input_stamp: tuple | None = None
    projection_id: str | None = None
    postings: dict | None = None


class SourcePublications:
    def __init__(self, tags):
        self.tags, self.repo, self.store = tags, tags.repo, tags.store
        self.root = self.store.path.parent.parent
        self._validated = None  # At most one immutable generation; never persisted or used for commit.
        self._paged_certificate = None
        self._certificate_validation = Lock()

    def build(self, tx, bid):
        rows = self.repo.rows(tx, "tag_source_builds", build_id=bid)
        require(rows, "NOT_FOUND", status=404)
        row = rows[0]
        frozen = checked(row["input_json"], row["checksum"])
        if frozen.get("build_version") == "source-publication-v2":
            validate_input(frozen)
        if row["chunks_json"] == checkpoints.MARK:
            ids = checkpoints.chunks(tx.connection.connection.driver_connection, bid, checkpoints.MARK)
            row = {**row, "chunks_json": json.dumps(ids, separators=(",", ":"))}
        return row

    def chunk(self, tx, cid):
        rows = self.repo.rows(tx, "tag_source_chunks", chunk_id=cid)
        require(rows, "TAG_ARTIFACT_INVALID")
        value = checked(rows[0]["data_json"], rows[0]["checksum"])
        require(
            rows[0]["checksum"] == cid
            and set(value) == ({"input_hash", "index", "rows", "storage"} if stable_chunk(value)
                               else {"input_hash", "index", "rows"})
            and isinstance(value["input_hash"], str)
            and type(value["index"]) is int
            and value["index"] >= 0
            and isinstance(value["rows"], list)
            and 0 < len(value["rows"]) <= 100
            and all(
                isinstance(r, dict)
                and set(r) == {"asset_id", "confirmed", "sources"}
                and isinstance(r["asset_id"], str)
                and isinstance(r["confirmed"], dict)
                and isinstance(r["sources"], dict)
                for r in value["rows"]
            ),
            "TAG_ARTIFACT_INVALID",
        )
        return value

    def save_chunk(self, tx, data):
        from pvi_core.kernel.tag_types import canonical

        return self.save_encoded_chunk(tx, canonical(data))

    def save_encoded_chunk(self, tx, encoded):
        identity = hashlib.sha256(encoded.encode()).hexdigest()
        if self.repo.rows(tx, "tag_source_chunks", chunk_id=identity):
            self.chunk(tx, identity)
        else:
            self.repo.insert(
                tx,
                "tag_source_chunks",
                dict(chunk_id=identity, data_json=encoded, checksum=identity, created_at=now()),
            )
        return identity

    @staticmethod
    def conflicting_concepts(source_rows, groups):
        supported = {
            tag["concept_id"] for row in source_rows.values() for tag in row["predicted"] if tag["concept_id"]
        }
        return {cid for group in groups if len(supported.intersection(group)) > 1 for cid in group}

    def read(self, tx, row, data):
        try:
            key = (row["projection_id"], row["checksum"], self.repo.read_integrity(tx))
            cached = self._validated
            if data is None and cached is not None and cached[0] == key:
                return cached[1]
            result = self._read(tx, row, checked(row["data_json"], row["checksum"]) if data is None else data)
            if data is None:
                self._validated = (key, result)
            return result
        except (KeyError, TypeError, ValueError) as exc:
            raise PVIError("TAG_ARTIFACT_INVALID", "来源集合投影结构损坏", 409) from exc

    def _metadata(self, tx, row, data):
        require(
            type(data.get("format_version")) is int
            and data["format_version"] == 3
            and data.get("projection_id") == row["projection_id"]
            and data.get("source_set_id") == row["source_set_id"]
            and data.get("taxonomy_revision") == row["taxonomy_revision"]
            and data.get("prediction_revision") == row["prediction_revision"],
            "TAG_ARTIFACT_INVALID",
        )
        definition = (
            self.tags.sources.definition(tx, data["source_set_id"]) if data["source_set_id"] else None
        )
        members = definition["members"] if definition else []
        groups = definition["conflict_groups"] if definition else []
        require(
            members == data.get("members")
            and set(data["source_headers"]) == {m["source_id"] for m in members},
            "TAG_ARTIFACT_INVALID",
        )
        sid = members[0]["source_id"] if len(members) == 1 else None
        header = data["source_headers"][sid] if sid else data["confirmed_header"]
        require(header.get("profile_id") == row["profile_id"], "TAG_ARTIFACT_INVALID")
        views = {}
        for member in members:
            source_id = member["source_id"]
            p = self.tags.profile(tx, member["profile_id"])
            h = data["source_headers"][source_id]
            require(
                h["profile_id"] == p["profile_id"]
                and h["fingerprint"] == p["fingerprint"]
                and h["policy_checksum"] == p["checksum"],
                "TAG_ARTIFACT_INVALID",
            )
            views[source_id] = {
                **h,
                "profile": p,
                "vocabulary": self.tags.vocabulary(tx, p["vocabulary_version"]),
            }
        return {
            **header,
            "projection_id": row["projection_id"],
            "taxonomy_revision": row["taxonomy_revision"],
            "prediction_revision": row["prediction_revision"],
            "source_set_id": data["source_set_id"],
            "members": members,
            "multi_source": len(members) > 1,
            "publication_coverage": data["coverage"],
            "source_views": views,
            "conflict_groups": groups,
            "confirmed_view": data["confirmed_header"],
        }, sid

    def _projection_rows(self, tx, data, index, *, verify_observations=True):
        chunk = self.chunk(tx, data["chunks"][index])
        if verify_observations:
            self.validate_observations(tx, chunk, data["source_headers"])
        require(
            chunk_belongs(chunk, data, index)
            and all(set(item["sources"]) == set(data["source_headers"]) for item in chunk["rows"]),
            "TAG_ARTIFACT_INVALID",
        )
        return chunk["rows"]

    def _scan(self, tx, data):
        ends = data.get("chunk_ends")
        if "chunk_ends" in data:
            require(isinstance(ends, list) and len(ends) == len(data["chunks"]), "TAG_ARTIFACT_INVALID")
        previous, count = None, 0
        for index in range(len(data["chunks"])):
            rows = self._projection_rows(tx, data, index)
            if ends is not None:
                for item in rows:
                    aid = item["asset_id"]
                    require(previous is None or previous < aid, "TAG_ARTIFACT_INVALID")
                    previous = aid
                require(previous == ends[index], "TAG_ARTIFACT_INVALID")
            count += len(rows)
            yield from rows
        require(count == data["asset_count"], "TAG_ARTIFACT_INVALID")

    def _materialize(self, metadata, sid, rows):
        groups = metadata["conflict_groups"]
        assets = {}
        confirmed_assets = {}
        source_assets = {source_id: {} for source_id in metadata["source_views"]}
        for item in rows:
            aid = item["asset_id"]
            require(aid not in assets, "TAG_ARTIFACT_INVALID")
            value = item["sources"][sid] if sid else item["confirmed"]
            if sid:
                conflicts = self.conflicting_concepts({sid: value}, groups)
                if conflicts:
                    rejected = [t for t in value["predicted"] if t["concept_id"] in conflicts]
                    value = {
                        **value,
                        "predicted": [t for t in value["predicted"] if t["concept_id"] not in conflicts],
                        "conflict_raw": sorted(set(value["conflict_raw"]) | {t["raw_tag"] for t in rejected}),
                        "conflict_concepts": sorted(set(value["conflict_concepts"]) | conflicts),
                    }
            assets[aid] = value
            confirmed_assets[aid] = item["confirmed"]
            for source_id, source_value in item["sources"].items():
                source_assets[source_id][aid] = source_value
        return {
            **metadata,
            "assets": assets,
            "source_views": {
                sid: {**source, "assets": source_assets[sid]}
                for sid, source in metadata["source_views"].items()
            },
            "confirmed_view": {**metadata["confirmed_view"], "assets": confirmed_assets},
        }

    def _read(self, tx, row, data):
        metadata, sid = self._metadata(tx, row, data)
        return self._materialize(metadata, sid, self._scan(tx, data))

    def paged_reader(self, tx, row, *, sealed_only=False):
        """Open a transaction-local reader for a committed ordered directory."""
        try:
            key = (row["projection_id"], row["checksum"], self.repo.read_integrity(tx))
            cached = self._paged_certificate
            if sealed_only and tx.connection.execute(
                text("SELECT value FROM app_state WHERE name=:name"),
                {"name": SOURCE_READ_SEAL + row["projection_id"]},
            ).scalar() != f"{key[2]}:{row['checksum']}":
                return None
            if cached is None or cached[0] != key:
                if not self._certificate_validation.acquire(blocking=False):
                    raise PVIError("TAG_PROJECTION_VALIDATING", "正在核验已发布标签，请稍后重试。", 503)
                try:
                    cached = self._paged_certificate
                    if cached is None or cached[0] != key:
                        data = checked(row["data_json"], row["checksum"])
                        if "chunk_ends" not in data:
                            return None
                        metadata, sid = self._metadata(tx, row, data)
                        sealed = tx.connection.execute(
                            text("SELECT value FROM app_state WHERE name=:name"),
                            {"name": SOURCE_READ_SEAL + row["projection_id"]},
                        ).scalar()
                        sealed = sealed == f"{key[2]}:{row['checksum']}"
                        if not sealed:
                            for _ in self._scan(tx, data):
                                pass
                        cached = self._paged_certificate = (key, data, metadata, sid, sealed)
                finally:
                    self._certificate_validation.release()
            _, data, metadata, sid, sealed = cached
            if sealed_only and not sealed:
                return None
            ends = data["chunk_ends"]
        except (KeyError, TypeError, ValueError) as exc:
            raise PVIError("TAG_ARTIFACT_INVALID", "来源集合投影目录损坏", 409) from exc

        @lru_cache(maxsize=2)
        def chunk(index):
            # The generation was checked against this transaction's integrity snapshot.
            return self._projection_rows(tx, data, index, verify_observations=False)

        def load(ids):
            wanted = set(ids)
            indexes = {bisect_left(ends, aid) for aid in wanted}
            rows = (
                item
                for i in sorted(indexes)
                if i < len(ends)
                for item in chunk(i)
                if item["asset_id"] in wanted
            )
            return self._materialize(metadata, sid, rows)

        def batches():
            for i in range(len(ends)):
                rows = self._projection_rows(tx, data, i, verify_observations=False)
                yield self._materialize(metadata, sid, rows)

        def segments():
            for i, cid in enumerate(data["chunks"]):
                def load_segment(index=i):
                    rows = self._projection_rows(tx, data, index, verify_observations=False)
                    return self._materialize(metadata, sid, rows)

                yield cid, load_segment

        return (load, batches, data["asset_count"], data.get("postings") if sealed else None,
                segments if sealed and data.get("reuse_directory") else None)

    def posting_index_input(self, tx, frozen, data, version, guard):
        row = {
            "projection_id": version, "taxonomy_revision": frozen["taxonomy_revision"],
            "prediction_revision": frozen["prediction_revision"], "source_set_id": frozen["source_set_id"],
            "profile_id": frozen["members"][0]["profile_id"] if len(frozen["members"]) == 1 else None,
        }
        metadata, sid = self._metadata(tx, row, data | {k: v for k, v in row.items() if k != "profile_id"})

        def batches():
            for index in range(len(data["chunks"])):
                guard()
                rows = self._projection_rows(tx, data, index, verify_observations=False)
                yield self._materialize(metadata, sid, rows)

        return {"data": self._materialize(metadata, sid, ()), "asset_count": data["asset_count"],
                "asset_batches": batches}

    def sealed_members(self, tx, projection_id):
        if not projection_id:
            return frozenset()
        row = self.projection_record(tx, projection_id)
        seal = tx.connection.execute(text("SELECT value FROM app_state WHERE name=:name"), {
            "name": SOURCE_READ_SEAL + projection_id,
        }).scalar()
        if seal != f"{self.repo.read_integrity(tx)}:{row['checksum']}":
            return frozenset()
        data = checked(row["data_json"], row["checksum"])
        if data.get("chunk_storage") != "stable-v1":
            return frozenset()
        return frozenset(data["chunks"])

    def verify_chunks(self, tx, frozen, data, guard, bid, *, reused=(), reuse_integrity=None, certified_spans=None):
        integrity = self.repo.read_integrity(tx)
        if reused:
            require(reuse_integrity == integrity, "SOURCE_CONTEXT_CHANGED")
            certified = self.sealed_members(tx, frozen.get("expected_projection_id")) & set(reused)
            require(certified == set(reused), "SOURCE_CONTEXT_CHANGED")
        else:
            certified = frozenset()
        build = self.build(tx, bid)
        require(build["checksum"] == data["input_hash"], "TAG_ARTIFACT_INVALID")
        artifact = build.get("input_artifact")
        input_stamp = stamp(self.root, artifact) if artifact is not None else None
        self.frozen_input(tx, build, expected=frozen)
        count = 0
        chunk_ends = []
        previous = None
        for index, cid in enumerate(data["chunks"]):
            guard()
            span = (certified_spans or {}).get(cid)
            if cid in certified and span is not None:
                start, end = span
                receipt = data["reuse_directory"][cid]
                require(start == count and start < end <= len(frozen["assets"])
                        and (previous is None or previous < receipt["first"])
                        and receipt["count"] == end - start
                        and receipt["first"] == frozen["assets"][start]["asset_id"]
                        and receipt["last"] == frozen["assets"][end - 1]["asset_id"], "TAG_ARTIFACT_INVALID")
                previous = receipt["last"]
                chunk_ends.append(previous)
                count = end
                continue
            chunk = self.chunk(tx, cid)
            if cid not in certified:
                self.validate_observations(tx, chunk, data["source_headers"])
            require(
                chunk_belongs(chunk, data, index)
                and [r["asset_id"] for r in chunk["rows"]]
                == [a["asset_id"] for a in frozen["assets"][count : count + len(chunk["rows"])]],
                "TAG_ARTIFACT_INVALID",
            )
            require(
                all(set(r["sources"]) == set(data["source_headers"]) for r in chunk["rows"]),
                "TAG_ARTIFACT_INVALID",
            )
            for item in chunk["rows"]:
                aid = item["asset_id"]
                require(previous is None or previous < aid, "TAG_ARTIFACT_INVALID")
                previous = aid
            chunk_ends.append(previous)
            count += len(chunk["rows"])
        require(count == data["asset_count"] == len(frozen["assets"]), "TAG_ARTIFACT_INVALID")
        if artifact is not None:
            require(stamp(self.root, artifact) == input_stamp, "SOURCE_CONTEXT_CHANGED")
        return VerifiedSourceChunks(data["input_hash"], tuple(data["chunks"]), tuple(chunk_ends), integrity,
                                    build["input_revision"], artifact, input_stamp)

    def commit(self, tx, frozen, data, bid, expected_job_id, verified):
        validate_input(frozen)
        guard = getattr(self, "initialization_commit_guard", None)
        if frozen["build_version"] == "source-publication-v2":
            require(guard is not None, "HANDLER_UNAVAILABLE")
            guard(tx, frozen)
        if "manual_review" in frozen:
            review = frozen["manual_review"]
            if stage := review.get("stage"):
                linked = tx.connection.exec_driver_sql("""
                    SELECT 1 FROM jobs j JOIN job_items i ON i.job_id=j.job_id
                    WHERE j.job_id=? AND i.item_key=? AND j.cancel_requested=0
                      AND j.state IN ('QUEUED','RUNNING')
                      AND json_extract(j.checkpoint_json,'$.phase')='PUBLISHING'
                      AND json_extract(j.checkpoint_json,'$.stage_id')=?
                      AND json_extract(j.checkpoint_json,'$.approval')=?
                      AND json_extract(j.checkpoint_json,'$.publication_job')=?
                """, (stage["operation"], "child:"+expected_job_id, stage["id"], review["token"], expected_job_id)).first()
                require(linked, "SELECTION_STALE")
            guard = getattr(self, "manual_review_guard", None)
            require(guard is not None, "HANDLER_UNAVAILABLE")
            guard(tx, frozen)
        if getattr(self, "scope_build_guard", None):
            self.scope_build_guard(tx, expected_job_id)
        from pvi_core.kernel.tag_types import canonical

        build = self.build(tx, bid)
        require(build["job_id"] == expected_job_id, "LEASE_LOST")
        require(build["checksum"] == data["input_hash"], "TAG_ARTIFACT_INVALID")
        require(json.loads(build["chunks_json"]) == data["chunks"], "TAG_ARTIFACT_INVALID")
        require(verified.input_hash == data["input_hash"] and verified.ids == tuple(data["chunks"]),
                "TAG_ARTIFACT_INVALID")
        require(self.repo.read_integrity(tx) == verified.integrity
                and build["input_revision"] == verified.input_revision, "SOURCE_CONTEXT_CHANGED")
        require(build.get("input_artifact") == verified.input_artifact, "SOURCE_CONTEXT_CHANGED")
        if verified.input_artifact is not None:
            require(stamp(self.root, verified.input_artifact) == verified.input_stamp, "SOURCE_CONTEXT_CHANGED")
        if frozen["source_set_id"]:
            require(
                self.tags.sources.definition(tx, frozen["source_set_id"]) == frozen["definition"],
                "SOURCE_SET_INVALID",
                status=503,
            )
        for source in frozen["sources"]:
            profile = self.tags.profile(tx, source["profile"]["profile_id"])
            require(
                all(
                    profile[k] == source["profile"][k]
                    for k in ("fingerprint", "vocabulary_version", "checksum", "model_source_id")
                ),
                "SOURCE_CONTEXT_CHANGED",
            )
            require(
                self.tags.vocabulary(tx, profile["vocabulary_version"]) == source["vocabulary"],
                "SOURCE_CONTEXT_CHANGED",
            )
        pointer = self.tags.sources.pointer(tx)
        require(
            pointer["source_set_id"] == frozen["previous_source_set_id"]
            and pointer["projection_id"] == frozen["expected_projection_id"]
            and pointer["activation_revision"] == frozen["activation_revision"],
            "SUPERSEDED",
        )
        for key in ["catalog", "taxonomy", "source_registry"]:
            require(
                self.store.revision(tx, key) == frozen[key + "_revision"],
                "SUPERSEDED" if key != "catalog" else "SELECTION_STALE",
            )
        if pointer["projection_id"]:
            old = self.repo.projection_header(tx, pointer["projection_id"])
            require(old["prediction_revision"] <= frozen["prediction_revision"], "SUPERSEDED")
        for member in frozen["members"]:
            require(
                self.tags.sources.get(tx, member["source_id"])["state"] == "AVAILABLE",
                "SOURCE_SCOPE_UNAVAILABLE",
            )
        version = verified.projection_id or uid()
        revision = self.store.bump(tx, "taxonomy")
        data = {
            **data,
            "chunk_ends": list(verified.ends),
            "projection_id": version,
            "taxonomy_revision": revision,
            "prediction_revision": frozen["prediction_revision"],
        }
        if verified.postings is not None:
            data["postings"] = verified.postings
        pid = frozen["members"][0]["profile_id"] if len(frozen["members"]) == 1 else None
        digest = checksum(data)
        self.repo.insert(
            tx,
            "tag_projections",
            dict(
                projection_id=version,
                profile_id=pid,
                taxonomy_revision=revision,
                prediction_revision=frozen["prediction_revision"],
                data_json=canonical(data),
                checksum=digest,
                created_at=now(),
                format_version=3,
                source_set_id=frozen["source_set_id"],
            ),
        )
        activation = pointer["activation_revision"] + int(frozen["activate"])
        self.repo.update(
            tx,
            "tag_source_active",
            {"singleton": 1},
            dict(
                source_set_id=frozen["source_set_id"], projection_id=version, activation_revision=activation
            ),
        )
        self.repo.update(
            tx,
            "tag_active",
            {"singleton": 1},
            dict(profile_id=pid, projection_id=version, activation_revision=activation),
        )
        if pointer["source_set_id"] != frozen["source_set_id"] or frozen["deactivate"]:
            settings = self.repo.rows(tx, "tag_prediction_settings", singleton=1)[0]
            self.repo.update(
                tx,
                "tag_prediction_settings",
                {"singleton": 1},
                dict(
                    revision=settings["revision"] + 1,
                    profile_id=pid,
                    source_set_id=frozen["source_set_id"],
                    auto_process_new=0,
                ),
            )
        self.repo.update(
            tx, "tag_source_builds", {"build_id": bid},
            {"state": "SUCCEEDED", "projection_id": version, "chunks_json": canonical(data["chunks"])}
        )
        tx.connection.exec_driver_sql("DELETE FROM tag_source_progress WHERE build_id=?", (bid,))
        self.store.audit(
            tx,
            "tags.source_set.publish",
            version,
            {
                "build_id": bid,
                "source_set_id": frozen["source_set_id"],
                "previous_source_set_id": frozen["previous_source_set_id"],
            },
        )
        tx.connection.execute(
            text("INSERT INTO app_state(name,value) VALUES(:name,:value)"),
            {"name": SOURCE_READ_SEAL + version, "value": f"{verified.integrity}:{digest}"},
        )
        return version, activation

    def projection_record(self, tx, identity):
        rows = self.repo.rows(tx, "tag_projections", projection_id=identity)
        require(rows, "TAG_ARTIFACT_INVALID")
        return rows[0]

    def build_records(self, tx, **filters):
        return self.repo.rows(tx, "tag_source_builds", **filters)

    def legacy_scope_suggestion(self, tx):
        """Use the last committed singleton-to-multi transition, never first current member."""
        pointer = self.tags.sources.pointer(tx)
        candidates = []
        for row in self.build_records(tx):
            if not row["projection_id"]:
                continue
            frozen = checked(row["input_json"], row["checksum"])
            previous = frozen["previous_source_set_id"]
            if len(frozen["members"]) < 2 or not previous or not frozen["activate"]:
                continue
            old = self.tags.sources.definition(tx, previous)["members"]
            if len(old) == 1:
                candidates.append((frozen["activation_revision"], old[0]["source_id"]))
        if len(pointer["members"]) == 1:
            sid = pointer["members"][0]["source_id"]
        else:
            sid = max(candidates)[1] if candidates else None
        available = sid is not None and sid in {m["source_id"] for m in pointer["members"]}
        if available:
            available = self.tags.sources.get(tx, sid)["state"] == "AVAILABLE"
        return {
            "source_id": sid if available else None,
            "reason_code": None if available else "LEGACY_SOURCE_NOT_RESOLVABLE",
            "prediction_scope": {"selection": "FIXED_SOURCES", "source_ids": [sid], "support": "ANY"}
            if available
            else None,
        }

    def frozen_input(self, tx, row, *, expected=None):
        require(row["state"] != "RETIRED", "SOURCE_PUBLICATION_RETIRED", "旧来源投影已回收。")
        header = checked(row["input_json"], row["checksum"])
        pages = self.repo.source_input_pages(tx, row["build_id"]) if MARKER in header else ()
        try:
            if row.get("input_artifact") is not None:
                require(MARKER in header and next(iter(pages), None) is None, "TAG_ARTIFACT_INVALID")
                pages = read_pages(self.root, row["input_artifact"])
            return read_input(header, pages, expected=expected)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise PVIError("TAG_ARTIFACT_INVALID", "来源集合输入分片结构损坏", 409) from exc

    def add_build(self, tx, row, pages=()):
        header = checked(row["input_json"], row["checksum"])
        if row.get("input_artifact") is not None:
            stamp(self.root, row["input_artifact"])
        require(row["chunks_json"] == "[]", "TAG_ARTIFACT_INVALID")
        self.repo.insert(tx, "tag_source_builds", row | {"chunks_json": checkpoints.MARK})
        tx.connection.exec_driver_sql("INSERT INTO tag_source_progress VALUES(?,0,?)",
                                      (row["build_id"], checkpoints.EMPTY))
        self.repo.insert_source_input_pages(tx, row["build_id"], header, pages)

    def update_build(self, tx, bid, values):
        require(
            set(values) <= {"job_id", "state", "projection_id"}, "VALIDATION_ERROR", status=422
        )
        self.repo.update(tx, "tag_source_builds", {"build_id": bid}, values)

    def append_checkpoint(self, tx, bid, chunks):
        checkpoints.append(tx.connection.connection.driver_connection, bid, chunks)

    def append_checkpoints(self, tx, bid, chunks, start):
        checkpoints.append_batch(tx.connection.connection.driver_connection, bid, chunks, start)

    def projection_header(self, tx, pid):
        return self.repo.projection_header(tx, pid)

    def group_records(self, tx, **filters):
        return self.repo.rows(tx, "tag_source_prediction_groups", **filters)

    def add_group(self, tx, row):
        checked(row["data_json"], row["checksum"])
        self.repo.insert(tx, "tag_source_prediction_groups", row)

    def retired_publications(self, tx, apply=False, *, batch=False):
        """Offline reclamation of superseded standalone source builds."""
        active = tx.connection.execute(text("""
            SELECT projection_id FROM tag_active WHERE projection_id IS NOT NULL
            UNION SELECT projection_id FROM tag_source_active WHERE projection_id IS NOT NULL
        """)).scalars().all()
        busy = tx.connection.execute(text("""
            SELECT 1 FROM jobs WHERE state IN ('QUEUED','RUNNING') LIMIT 1
        """)).scalar()
        require(not busy, "SOURCE_PUBLICATION_BUSY", "请等待后台任务完成后再回收来源投影。")
        rows = tx.connection.execute(text("""
            SELECT b.build_id,b.job_id,b.projection_id,b.input_json,b.checksum,p.data_json AS projected_json,p.checksum AS projected_checksum,
                   (SELECT h.handoff_id FROM ingest_handoff_publications h WHERE h.job_id=b.job_id) AS handoff
            FROM tag_source_builds b
            JOIN tag_projections p USING(projection_id)
            JOIN jobs j ON j.job_id=b.job_id
            WHERE b.state='SUCCEEDED' AND j.state='SUCCEEDED' AND p.format_version=3
              AND b.input_artifact IS NULL
              AND NOT EXISTS (SELECT 1 FROM tag_projection_builds old WHERE old.projection_id=p.projection_id)
              AND NOT EXISTS (SELECT 1 FROM tag_source_builds other
                             WHERE other.projection_id=p.projection_id AND other.build_id!=b.build_id)
        """)).mappings()
        retired = []
        for row in rows:
            if row["projection_id"] in active:
                continue
            header = checked(row["input_json"], row["checksum"])
            projected = checked(row["projected_json"], row["projected_checksum"])
            if header.get("build_version") != "source-publication-v1" or projected.get("postings"):
                continue
            if header.get("scope_handoff_id") != row["handoff"] or header.get("previous_source_set_id") not in (
                None, header.get("source_set_id"),
            ):
                continue
            retired.append((row["build_id"], row["projection_id"], bool(row["handoff"])))
        if batch:
            retired = retired[:1]
        if apply:
            for bid, pid, scoped in retired:
                if scoped:
                    # The completed ingest still owns the original signed build header.
                    tx.connection.execute(text("DELETE FROM tag_source_input_pages WHERE build_id=:id"), {"id": bid})
                    tx.connection.execute(text("""UPDATE tag_source_builds
                        SET state='RETIRED',projection_id=NULL,chunks_json='[]' WHERE build_id=:id"""), {"id": bid})
                else:
                    tx.connection.execute(text("DELETE FROM tag_source_builds WHERE build_id=:id"), {"id": bid})
                tx.connection.execute(text("DELETE FROM tag_projections WHERE projection_id=:id"), {"id": pid})
                tx.connection.execute(text("DELETE FROM app_state WHERE name=:key"), {"key": SOURCE_READ_SEAL + pid})
            if retired:
                self.store.audit(tx, "tags.projection.reclaim", uid(), {"retired": len(retired)})
        return {"retired_projections": len(retired), **self.gc(tx, apply=apply, batch=batch)}

    def gc(self, tx, apply=False, *, batch=False):

        self.tags.available()
        checkpoints.validate_layout(tx.connection.connection.driver_connection)
        protected = set()
        for row in self.repo.rows(tx, "tag_projections"):
            if row["format_version"] == 3:
                protected.update(checked(row["data_json"], row["checksum"])["chunks"])
        for row in self.repo.rows(tx, "tag_source_builds"):
            protected.update(checkpoints.chunks(tx.connection.connection.driver_connection,
                                                row["build_id"], row["chunks_json"]))
        candidates = []
        selected_bytes = 0
        for cid, size in tx.connection.execute(text(
            "SELECT chunk_id,length(CAST(data_json AS BLOB)) FROM tag_source_chunks ORDER BY chunk_id"
        )):
            if cid in protected:
                continue
            if batch and candidates and (len(candidates) >= 64 or selected_bytes + size > 32 * 1024**2):
                break
            candidates.append(cid)
            selected_bytes += size
        if apply:
            self.repo.delete_source_chunks(tx, candidates)
            self.store.audit(tx, "tags.source_chunks.gc", uid(), {"deleted": len(candidates)})
        return {
            "dry_run": not apply,
            "candidate_ids": candidates,
            "protected_count": len(protected),
            "deleted": len(candidates) if apply else 0,
        }

    @staticmethod
    def observation_batches(chunk, headers, *, existing=None):
        batch = []
        for item in chunk["rows"]:
            for sid, asset in item["sources"].items():
                if existing and item["asset_id"] in existing.get(sid, ()):
                    continue
                for tag in asset["predicted"]:
                    batch.append(
                        dict(
                            observation_id=tag["observation_id"],
                            asset_id=item["asset_id"],
                            import_batch_id=None,
                            prediction_id=tag["prediction_id"],
                            label_id=tag["label_id"],
                            score=tag["score"],
                            model_fingerprint=headers[sid]["fingerprint"],
                            raw_tag=tag["raw_tag"],
                            raw_category=tag["category"],
                            origin_kind="MODEL",
                            review_status="UNREVIEWED",
                            source_unknown=0,
                            observed_at=tag["observed_at"],
                        )
                    )
                    if len(batch) == 500:
                        yield batch
                        batch = []
        if batch:
            yield batch

    def validate_observations(self, tx, chunk, headers):
        for batch in self.observation_batches(chunk, headers):
            actual = self.repo.observations_by_ids(tx, [o["observation_id"] for o in batch])
            require(all(actual.get(o["observation_id"]) == o for o in batch), "TAG_ARTIFACT_INVALID")

    def materialize(self, tx, batch):
        require(len(batch) <= 500, "PROJECTION_BUDGET_EXCEEDED", status=413)
        existing = self.repo.observations_by_ids(tx, [item["observation_id"] for item in batch])
        inserts = []
        for observation in batch:
            identity = observation["observation_id"]
            if identity in existing:
                require(existing[identity] == observation, "TAG_ARTIFACT_INVALID")
            else:
                inserts.append(observation)
                existing[identity] = observation
        self.repo.insert_observations(tx, inserts)
