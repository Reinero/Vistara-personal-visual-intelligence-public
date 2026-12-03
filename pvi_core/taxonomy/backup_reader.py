"""Read and verify historical source storage for database backup and restore."""
import json
import sqlite3
from contextlib import closing
from functools import lru_cache

from pvi_core.kernel.tag_types import checked
from pvi_core.kernel.types import PVIError
from pvi_core.taxonomy.adapters import source_checkpoints
from pvi_core.taxonomy.adapters.source_page_storage import INLINE_PAGE_SQL, POOL_TRIGGERS, SHARED_PAGE_SQL
from pvi_core.taxonomy.adapters.source_page_storage import SHARED_PAGE_CODEC as SHARED_PAGE_CODEC
from pvi_core.taxonomy.adapters.source_page_storage import SHARED_PAGE_REVISION as SHARED_PAGE_REVISION
from pvi_core.taxonomy.source_input_artifact import read_pages as read_source_input_pages

CHECKPOINT_REVISION = source_checkpoints.REVISION


def validate_source_backup(database_path, *, progress=None):
    from pvi_core.kernel.confirmed_initialization import validate_input
    from pvi_core.kernel.source_publication_input import MARKER, read_input
    from pvi_core.taxonomy.source_publication import chunk_belongs, stable_chunk

    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tag_source_chunks'"
            ).fetchone():
                return
            has_pages = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tag_source_input_pages'"
            ).fetchone()
            has_pool = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tag_source_input_blobs'"
            ).fetchone()
            if has_pool:
                triggers = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
                for name, definition in POOL_TRIGGERS.items():
                    if " ".join((triggers.get(name) or "").split()) != " ".join(definition.split()):
                        raise ValueError("missing or modified frozen page pool trigger")
                if db.execute("""SELECT 1 FROM tag_source_input_blobs b WHERE NOT EXISTS(
                    SELECT 1 FROM tag_source_input_pages p WHERE p.blob_digest=b.digest) LIMIT 1""").fetchone():
                    raise ValueError("unreferenced frozen page payload")
            identities = {}

            def read_chunk(cid):
                row = db.execute(
                    "SELECT data_json, checksum FROM tag_source_chunks WHERE chunk_id=?", (cid,)
                ).fetchone()
                if not row or row["checksum"] != cid:
                    raise ValueError("missing or invalid source chunk")
                content = checked(row["data_json"], cid)
                identity = {key: content[key] for key in ("storage", "input_hash", "index") if key in content}
                if cid not in identities and len(identities) >= 8192:
                    identities.pop(next(iter(identities)))
                identities[cid] = identity
                return content, identity

            def verify_rows(content):
                observations = set()
                asset_ids = []
                for asset in content["rows"]:
                    asset_ids.append(asset["asset_id"])
                    for value in asset["sources"].values():
                        observations.update(t["observation_id"] for t in value["predicted"])
                ids = list(observations)
                for offset in range(0, len(ids), 500):
                    batch = ids[offset:offset + 500]
                    binds = ",".join("?" for _ in batch)
                    actual = db.execute(
                        f"SELECT count(*) FROM tag_raw_observations WHERE origin_kind='MODEL' "
                        f"AND observation_id IN ({binds})", batch,
                    ).fetchone()[0]
                    if actual != len(batch):
                        raise ValueError("missing model observation")
                return asset_ids

            @lru_cache(maxsize=8192)
            def verify_ordered_chunk(cid):
                content, identity = read_chunk(cid)
                asset_ids = verify_rows(content)
                if not asset_ids or any(left >= right for left, right in zip(asset_ids, asset_ids[1:])):
                    raise ValueError("unordered or empty source chunk")
                return identity, asset_ids[0], asset_ids[-1], len(asset_ids)

            projections = db.execute("SELECT * FROM tag_projections WHERE format_version=3")
            for number, row in enumerate(projections):
                if progress and number % 8 == 0:
                    progress(f"正在核验历史标签索引 · 已核验 {number:,} 代")
                data = checked(row["data_json"], row["checksum"])
                if (
                    data.get("format_version") != 3
                    or data.get("projection_id") != row["projection_id"]
                    or data.get("source_set_id") != row["source_set_id"]
                ):
                    raise ValueError("projection identity")
                ends = data.get("chunk_ends")
                if "chunk_ends" in data and (not isinstance(ends, list) or len(ends) != len(data["chunks"])):
                    raise ValueError("invalid source chunk directory")
                aids = set()
                previous, count = None, 0
                for index, cid in enumerate(data["chunks"]):
                    if ends is None:
                        content, identity = read_chunk(cid)
                        asset_ids = verify_rows(content)
                        for aid in asset_ids:
                            if aid in aids:
                                raise ValueError("duplicate asset")
                            aids.add(aid)
                        count += len(asset_ids)
                    else:
                        identity, first, last, size = verify_ordered_chunk(cid)
                        if (previous is not None and first <= previous) or last != ends[index]:
                            raise ValueError("source chunk directory mismatch")
                        previous = last
                        count += size
                    if not chunk_belongs(identity, data, index):
                        raise ValueError("source chunk ownership mismatch")
                if count != data["asset_count"]:
                    raise ValueError("missing asset")
            if db.execute("SELECT version_num FROM alembic_version").fetchone()[0] >= source_checkpoints.REVISION:
                source_checkpoints.validate_layout(db)
            builds = db.execute("SELECT * FROM tag_source_builds")
            for number, row in enumerate(builds):
                if progress and number % 16 == 0:
                    progress(f"正在核验标签发布记录 · 已核验 {number:,} 批")
                header = checked(row["input_json"], row["checksum"])
                if row["state"] == "RETIRED":
                    bound = db.execute("""SELECT h.handoff_id FROM ingest_handoff_publications h
                        JOIN jobs j USING(job_id) WHERE j.job_id=? AND j.state='SUCCEEDED'""",
                        (row["job_id"],)).fetchone()
                    if (not bound or not header.get("scope_handoff_id") or bound[0] != header["scope_handoff_id"]
                            or row["projection_id"] is not None or row["chunks_json"] != "[]"
                            or row["input_artifact"] is not None
                            or db.execute("SELECT 1 FROM tag_source_input_pages WHERE build_id=?", (row["build_id"],)).fetchone()):
                        raise ValueError("retired publication binding changed")
                    continue
                if MARKER in header and not has_pages:
                    raise ValueError("source input page table missing")
                pages = db.execute(
                    SHARED_PAGE_SQL if has_pool else INLINE_PAGE_SQL,
                    {"id": row["build_id"]},
                ) if has_pages else ()
                if MARKER not in header and next(iter(pages), None) is not None:
                    raise ValueError("unexpected source input page")
                if "input_artifact" in row.keys() and row["input_artifact"] is not None:
                    if MARKER not in header or next(iter(pages), None) is not None:
                        raise ValueError("source input storage mismatch")
                    pages = read_source_input_pages(database_path.parent, row["input_artifact"])
                frozen = validate_input(read_input(header, pages, materialize=False))
                if frozen["build_version"] == "source-publication-v2":
                    owner = db.execute("SELECT value FROM app_state WHERE name='local_user_id'").fetchone()[0]
                    if frozen["initialization_guard"]["expected_context"]["store_id"] != owner:
                        raise ValueError("initialization store mismatch")
                    job = db.execute("SELECT * FROM jobs WHERE job_id=?", (row["job_id"],)).fetchone()
                    if (
                        not job
                        or job["kind"] != "workflows.tags.source_set_build"
                        or json.loads(job["payload_json"])["build_id"] != row["build_id"]
                    ):
                        raise ValueError("initialization job mismatch")
                for index, cid in enumerate(source_checkpoints.chunks(db, row["build_id"], row["chunks_json"])):
                    identity = identities.get(cid)
                    if identity is None:
                        _, identity = read_chunk(cid)
                    if not stable_chunk(identity) and (
                        identity["input_hash"] != row["checksum"] or identity["index"] != index
                    ):
                        raise ValueError("checkpoint identity")
    except (OSError, ValueError, KeyError, TypeError, sqlite3.DatabaseError, PVIError) as exc:
        raise PVIError("BACKUP_CORRUPT", "来源集合分片或引用损坏", 409) from exc


def has_row_progress(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='tag_source_progress'").fetchone():
            return False
        return bool(db.execute("SELECT 1 FROM tag_source_builds WHERE chunks_json=? LIMIT 1",
                               (source_checkpoints.MARK,)).fetchone())


def requires_stable_source_reader(database_path):
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='tag_source_chunks'").fetchone():
            return False
        return bool(db.execute("""SELECT 1 FROM tag_projections
            WHERE json_extract(data_json,'$.chunk_storage')='stable-v1'
            UNION ALL SELECT 1 FROM tag_source_builds WHERE state='RETIRED'
            UNION ALL SELECT 1 FROM tag_source_chunks
                WHERE substr(data_json,-24) LIKE '%"storage":"stable-v1"}'
            LIMIT 1""").fetchone())


def requires_source_input_page_codec(database_path):
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='tag_source_input_pages'").fetchone():
            return False
        return bool(db.execute(
            "SELECT 1 FROM tag_source_input_pages WHERE typeof(data_json)='blob' LIMIT 1"
        ).fetchone())


def requires_shared_source_pages(database_path):
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='tag_source_input_blobs'").fetchone():
            return False
        return bool(db.execute("SELECT 1 FROM tag_source_input_blobs LIMIT 1").fetchone())
