import hashlib
import json
import os
import shutil
import sqlite3
from contextlib import ExitStack, closing
from pathlib import Path

from filelock import FileLock
from sqlalchemy import text

from pvi_core.kernel.correction_events import validate_ledger
from pvi_core.kernel.source_publication_input import PAGE_CODEC
from pvi_core.kernel.tag_types import checked
from pvi_core.kernel.tag_types import checksum as content_checksum
from pvi_core.kernel.types import PVIError
from pvi_core.people.ann import ARTIFACT as PEOPLE_ANN_ARTIFACT
from pvi_core.people.ann import ROOT as PEOPLE_ANN_ROOT
from pvi_core.people.ann import artifact_paths as people_ann_artifact_paths
from pvi_core.platform.adapters.mixed_album_backup import requires_mixed_album_reader
from pvi_core.platform.file_safety import directory_guard, has_link
from pvi_core.taxonomy.adapters.source_page_storage import (
    INLINE_PAGE_SQL,
    POOL_TRIGGERS,
    SHARED_PAGE_CODEC,
    SHARED_PAGE_REVISION,
    SHARED_PAGE_SQL,
)
from pvi_core.taxonomy.adapters import source_checkpoints
from pvi_core.taxonomy.source_input_artifact import ARTIFACT as SOURCE_INPUT_ARTIFACT
from pvi_core.taxonomy.source_input_artifact import ROOT as SOURCE_INPUT_ROOT
from pvi_core.taxonomy.source_input_artifact import read_pages as read_source_input_pages
from pvi_core.taxonomy.source_input_artifact import reference as source_input_reference
from pvi_core.taxonomy.tag_index_storage import POSTINGS_FILE, ROOT as SOURCE_POSTINGS_ROOT
from pvi_core.taxonomy.tag_index_storage import reference as source_postings_reference
from pvi_core.vision.adapters.prediction_pack import FRAME_REF, PACK_MEMBER, PACK_ROOT, PredictionPackReaders, read_frame


def _maintenance_path(value):
    requested = Path(os.path.abspath(value))
    if has_link(requested) or requested.resolve() != requested or has_link(requested):
        raise PVIError("INVALID_MAINTENANCE_PATH", "维护路径不能包含链接或重解析点", 422)
    return requested


def _validate_corrections(database_path):
    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            if db.execute("PRAGMA foreign_key_check").fetchall():
                raise ValueError("foreign key closure")
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tag_correction_events'"
            ).fetchone():
                validate_ledger([dict(r) for r in db.execute("SELECT * FROM tag_correction_events")])
    except (OSError, ValueError, TypeError, sqlite3.DatabaseError, PVIError) as exc:
        raise PVIError("BACKUP_CORRUPT", "纠错通道、修订或父引用损坏", 409) from exc


def _validate_prediction_outputs(database_path: Path, root: Path, files):
    """Validate immutable outputs; return whether registered v2 input evidence exists."""
    from pvi_core.kernel.execution_recipes import validate_recipe
    from pvi_core.kernel.model_inputs import validate_evidence
    from pvi_core.vision.tagging import content_identity

    requires_v4 = False
    try:
        with (
            closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as database,
            closing(PredictionPackReaders(root, files)) as packs,
        ):
            if not database.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tag_prediction_artifacts'"
            ).fetchone():
                return False
            database.row_factory = sqlite3.Row
            recipes = {}
            manifests = {}
            if database.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tag_execution_recipes'"
            ).fetchone():
                for recipe_row in database.execute("SELECT * FROM tag_execution_recipes"):
                    fingerprint = recipe_row["fingerprint"]
                    recipe_id = recipe_row["execution_recipe_id"]
                    recipe = checked(recipe_row["recipe_json"], recipe_id)
                    if validate_recipe(recipe, fingerprint) != recipe_id:
                        raise ValueError("execution recipe identity mismatch")
                    recipes[recipe_id] = fingerprint
            rows = database.execute(
                "SELECT p.*,m.manifest_json AS registered_manifest,m.checksum AS manifest_checksum,"
                "a.sha256 AS registered_asset_sha256 "
                "FROM tag_prediction_artifacts p LEFT JOIN tagger_manifests m USING(fingerprint) "
                "LEFT JOIN assets a ON a.asset_id=p.asset_id"
            )
            for row in rows:
                ref = row["output_ref"]
                if (
                    not isinstance(ref, str)
                    or "\\" in ref
                    or ":" in ref
                    or any(part in {"", ".", ".."} for part in ref.split("/"))
                    or not ref.startswith("tag-predictions/")
                    or not (ref.endswith(".json") or FRAME_REF.fullmatch(ref))
                ):
                    raise PVIError("BACKUP_CORRUPT", "Required prediction output missing from backup", 409)
                if ref.startswith(PACK_ROOT + "/"):
                    raw = packs.read(ref, row["checksum"]).decode("utf-8")
                else:
                    path = root / ref
                    if ref not in files or not path.resolve().is_relative_to(root) or path.is_symlink():
                        raise PVIError("BACKUP_CORRUPT", "Unsafe or missing prediction output", 409)
                    raw = read_frame(path, row["checksum"]).decode("utf-8") if FRAME_REF.fullmatch(ref) else path.read_text(encoding="utf-8")
                output = checked(raw, row["checksum"])
                version = output.get("format_version")
                recipe_id = row["execution_recipe_id"] if "execution_recipe_id" in row.keys() else None
                if type(version) is not int or version not in (1, 2, 3):
                    raise ValueError("unknown prediction output format")
                if (version == 3) != (recipe_id is not None) or output.get("execution_recipe_id") != recipe_id:
                    raise ValueError("prediction recipe/format mismatch")
                if recipe_id is not None and recipes.get(recipe_id) != row["fingerprint"]:
                    raise ValueError("prediction execution recipe ownership mismatch")
                if version == 1:
                    if {"input_provenance", "execution_recipe_id"} & output.keys():
                        raise ValueError("v2 evidence disguised as legacy output")
                    continue
                requires_v4 = True
                fingerprint = row["fingerprint"]
                manifest = manifests.get(fingerprint)
                if manifest is None:
                    manifest = checked(row["registered_manifest"], row["manifest_checksum"])
                    if (
                        content_checksum(content_identity(manifest)) != fingerprint
                        or len(manifest["label_data"]) != manifest["output_dimension"]
                    ):
                        raise ValueError("prediction manifest identity mismatch")
                    if len(manifests) >= 8:
                        manifests.clear()
                    manifests[fingerprint] = manifest
                if (
                    set(output)
                    != {
                        "format_version",
                        "asset_sha256",
                        "fingerprint",
                        "label_manifest_hash",
                        "scores",
                        "input_provenance",
                    }
                    | ({"execution_recipe_id"} if recipe_id is not None else set())
                    or row["asset_sha256"] != row["registered_asset_sha256"]
                    or output["asset_sha256"] != row["asset_sha256"]
                    or output["fingerprint"] != row["fingerprint"]
                    or output["label_manifest_hash"] != row["label_manifest_hash"]
                    or row["label_manifest_hash"] != manifest["labels"]["sha256"]
                    or not isinstance(output["scores"], list)
                    or len(output["scores"]) != manifest["output_dimension"]
                    or any(type(v) not in (int, float) or not 0 <= v <= 1 for v in output["scores"])
                ):
                    raise ValueError("prediction input/output ownership mismatch")
                validate_evidence(output["input_provenance"], row["asset_sha256"], row["fingerprint"], manifest)
        return requires_v4
    except (OSError, ValueError, TypeError, KeyError, ImportError, sqlite3.DatabaseError, PVIError) as exc:
        raise PVIError("BACKUP_CORRUPT", "Required prediction output is missing or corrupt", 409) from exc


def _requires_recipe_reader(database_path):
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tag_execution_recipes'"
        ).fetchone():
            return False
        return db.execute("SELECT 1 FROM tag_execution_recipes LIMIT 1").fetchone() is not None


def _referenced_pack_directories(database_path):
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tag_prediction_artifacts'"
        ).fetchone():
            return set()
        prefix_end = len(PACK_ROOT) + 1 + 32
        return {
            directory
            for (directory,) in db.execute(
                "SELECT DISTINCT substr(output_ref,1,?) FROM tag_prediction_artifacts WHERE output_ref LIKE ?",
                (prefix_end, PACK_ROOT + "/%"),
            )
        }


def _people_ann_files(database_path):
    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT value FROM app_state WHERE name='people_ann_active'").fetchone()
            return people_ann_artifact_paths(row[0]) if row else {}
    except (ValueError, TypeError, sqlite3.DatabaseError, PVIError) as exc:
        raise PVIError("BACKUP_CORRUPT", "人物候选索引引用损坏", 409) from exc


def _source_postings_files(database_path):
    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            names = {row[1] for row in db.execute("PRAGMA table_info(tag_projections)")}
            if "format_version" not in names:
                return {}
            return dict(
                source_postings_reference(identity, checked(raw, digest)["postings"])
                for identity, raw, digest in db.execute(
                    "SELECT projection_id,data_json,checksum FROM tag_projections "
                    "WHERE format_version=3 AND json_type(data_json,'$.postings') IS NOT NULL"
                )
            )
    except (ValueError, TypeError, sqlite3.DatabaseError, PVIError) as exc:
        raise PVIError("BACKUP_CORRUPT", "来源倒排索引引用损坏", 409) from exc


def _source_input_files(database_path):
    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(tag_source_builds)")}
            if "input_artifact" not in columns:
                return {}
            return dict(source_input_reference(row[0]) for row in db.execute(
                "SELECT input_artifact FROM tag_source_builds WHERE input_artifact IS NOT NULL"
            ))
    except (ValueError, TypeError, sqlite3.DatabaseError, PVIError) as exc:
        raise PVIError("BACKUP_CORRUPT", "冻结来源输入引用损坏", 409) from exc


def _validate_source_chunks(database_path):
    from pvi_core.taxonomy.source_publication import chunk_belongs, stable_chunk
    from pvi_core.kernel.confirmed_initialization import validate_input
    from pvi_core.kernel.source_publication_input import MARKER, read_input

    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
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
            for row in db.execute("SELECT * FROM tag_projections WHERE format_version=3"):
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
                    chunk = db.execute("SELECT * FROM tag_source_chunks WHERE chunk_id=?", (cid,)).fetchone()
                    if not chunk:
                        raise ValueError("missing source chunk")
                    content = checked(chunk["data_json"], chunk["checksum"])
                    if (
                        content_checksum(content) != cid
                        or not chunk_belongs(content, data, index)
                    ):
                        raise ValueError("source chunk identity")
                    observations = set()
                    for asset in content["rows"]:
                        aid = asset["asset_id"]
                        if ends is None:
                            if aid in aids:
                                raise ValueError("duplicate asset")
                            aids.add(aid)
                        elif previous is not None and aid <= previous:
                            raise ValueError("unordered source chunk")
                        previous = aid
                        count += 1
                        for value in asset["sources"].values():
                            observations.update(t["observation_id"] for t in value["predicted"])
                    if ends is not None and (not content["rows"] or previous != ends[index]):
                        raise ValueError("source chunk directory mismatch")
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
                if count != data["asset_count"]:
                    raise ValueError("missing asset")
            if db.execute("SELECT version_num FROM alembic_version").fetchone()[0] >= source_checkpoints.REVISION:
                source_checkpoints.validate_layout(db)
            for row in db.execute("SELECT * FROM tag_source_builds"):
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
                    chunk = db.execute("SELECT * FROM tag_source_chunks WHERE chunk_id=?", (cid,)).fetchone()
                    if not chunk:
                        raise ValueError("missing checkpoint chunk")
                    content = checked(chunk["data_json"], chunk["checksum"])
                    if (
                        content_checksum(content) != cid
                        or (not stable_chunk(content) and
                            (content["input_hash"] != row["checksum"] or content["index"] != index))
                    ):
                        raise ValueError("checkpoint identity")
    except (OSError, ValueError, KeyError, TypeError, sqlite3.DatabaseError, PVIError) as exc:
        raise PVIError("BACKUP_CORRUPT", "来源集合分片或引用损坏", 409) from exc


def _validate_read_integrity(database_path):
    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            version = db.execute("SELECT version_num FROM alembic_version").fetchone()[0]
            schema = int(version.split("_", 1)[0])
            if schema < 17:
                return
            row = db.execute("SELECT revision FROM tag_read_integrity WHERE singleton=1").fetchone()
            if not row or type(row[0]) is not int or row[0] < 0:
                raise ValueError("Invalid read integrity watermark")
            triggers = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
            for table in (
                "tag_source_chunks",
                "tag_raw_observations",
                "tag_projections",
                "tag_prediction_profiles",
                "tag_vocabularies",
                "tag_source_sets",
                "tag_profile_source_links",
                "tag_model_sources",
                "tagger_manifests",
            ):
                for operation in ("UPDATE", "DELETE"):
                    name = f"read_integrity_{table}_{operation.lower()}"
                    expected = f"CREATE TRIGGER {name} AFTER {operation} ON {table} BEGIN UPDATE tag_read_integrity SET revision=revision+1 WHERE singleton=1; END"
                    if triggers.get(name) != expected:
                        raise ValueError("Missing or modified read invalidation trigger")
            if schema >= 32:
                _validate_people_change_triggers(triggers)
            if schema >= 33:
                _validate_source_revision_triggers(db, triggers)
    except (ValueError, TypeError, KeyError, sqlite3.DatabaseError) as exc:
        raise PVIError("BACKUP_CORRUPT", "读取失效水位或触发器损坏", 409) from exc


def _validate_people_change_triggers(triggers):
    for operation, row in (("INSERT", "new"), ("DELETE", "old")):
        name = f"people_face_changes_{operation.lower()}"
        expected = (f"CREATE TRIGGER {name} AFTER {operation} ON people_faces "
                    f"BEGIN INSERT INTO people_face_changes(face_id) VALUES({row}.id); END")
        if triggers.get(name) != expected:
            raise ValueError("Missing or modified people change trigger")
    if triggers.get("people_face_changes_update") != (
        "CREATE TRIGGER people_face_changes_update AFTER UPDATE OF id,asset_id,feature ON people_faces "
        "WHEN old.id IS NOT new.id OR old.asset_id IS NOT new.asset_id OR old.feature IS NOT new.feature "
        "BEGIN INSERT INTO people_face_changes(face_id) VALUES(old.id); "
        "INSERT INTO people_face_changes(face_id) SELECT new.id WHERE new.id IS NOT old.id; END"
    ):
        raise ValueError("Missing or modified people change trigger")


def _validate_source_revision_triggers(db, triggers):
    for table, field in (("tag_source_builds", "input_revision"), ("tag_assignment_integrity", "revision")):
        bad = db.execute(f"SELECT 1 FROM {table} WHERE typeof({field}) != 'integer' OR {field}<0 LIMIT 1").fetchone()
        if bad:
            raise ValueError("Invalid source verification revision")
    for operation, rows in (("INSERT", ("new",)), ("UPDATE", ("old", "new")), ("DELETE", ("old",))):
        ids = ",".join(f"{row}.build_id" for row in rows)
        name = f"tag_source_input_revision_{operation.lower()}"
        expected = (f"CREATE TRIGGER {name} AFTER {operation} ON tag_source_input_pages BEGIN UPDATE "
                    f"tag_source_builds SET input_revision=input_revision+1 WHERE build_id IN ({ids}); END")
        if triggers.get(name) != expected:
            raise ValueError("Missing or modified source input revision trigger")
        name = f"tag_assignment_integrity_{operation.lower()}"
        updates = " ".join(
            f"INSERT INTO tag_assignment_integrity VALUES({row}.profile_id,1) "
            "ON CONFLICT(profile_id) DO UPDATE SET revision=revision+1;"
            for row in rows
        )
        expected = f"CREATE TRIGGER {name} AFTER {operation} ON tag_prediction_assignments BEGIN {updates} END"
        if triggers.get(name) != expected:
            raise ValueError("Missing or modified source assignment revision trigger")


# Single registration point: every offline persistent format runs for BOTH backup and restore.
DATABASE_VALIDATORS = {
    "source_publication": _validate_source_chunks,
    "correction_ledger": _validate_corrections,
    "read_integrity": _validate_read_integrity,
}


def _validate_scope_manifests(database_path, root, files):
    import math

    from pvi_core.kernel.ingest_manifest import manifest_limit, validate_manifest

    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            version = db.execute("SELECT version_num FROM alembic_version").fetchone()[0]
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if int(version.split("_", 1)[0]) < 18:
                if {"ingest_preparations", "ingest_batches"} & tables:
                    raise ValueError("scope schema does not match version")
                return
            if not {"ingest_preparations", "ingest_batches"} <= tables:
                raise ValueError("scope tables missing")
            expected = {
                "ingest_input_immutable": "CREATE TRIGGER ingest_input_immutable BEFORE UPDATE OF library_id,library_revision,root_identity,selection_json,limits_json ON ingest_preparations BEGIN SELECT RAISE(ABORT,'immutable scope input'); END",
                "ingest_manifest_immutable": "CREATE TRIGGER ingest_manifest_immutable BEFORE UPDATE OF manifest_ref,manifest_hash ON ingest_preparations WHEN OLD.manifest_ref IS NOT NULL BEGIN SELECT RAISE(ABORT,'immutable scope manifest'); END",
                "ingest_batch_immutable": "CREATE TRIGGER ingest_batch_immutable BEFORE UPDATE OF preparation_id, input_manifest_ref,input_manifest_hash,mode ON ingest_batches BEGIN SELECT RAISE(ABORT,'immutable batch input'); END",
            }
            triggers = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
            for name, sql in expected.items():
                if " ".join((triggers.get(name) or "").split()) != sql:
                    raise ValueError("scope immutable trigger missing or modified")
            for raw in db.execute("SELECT * FROM ingest_preparations"):
                row = dict(raw)
                job = db.execute("SELECT * FROM jobs WHERE job_id=?", (row["job_id"],)).fetchone()
                payload = json.loads(job["payload_json"]) if job else None
                if (
                    not job
                    or job["kind"] != "assets.scope_prepare"
                    or job["library_id"] != row["library_id"]
                    or not isinstance(payload, dict)
                    or payload.get("payload_version") != (2 if "tag_context" in payload else 1)
                    or payload.get("preparation_id") != row["preparation_id"]
                ):
                    raise ValueError("scope task identity mismatch")
                if payload.get("payload_version") == 2:
                    from pvi_core.kernel.ingest_handoff import validate_source_context
                    validate_source_context(payload["tag_context"])
                    if not payload["tag_context"].get("review_sources"):
                        raise ValueError("scan request has no selected sources")
                ref = row["manifest_ref"]
                if ref is None:
                    if (
                        row["accepted_batch_id"]
                        or row["manifest_hash"]
                        or job["state"] == "SUCCEEDED"
                        or row["ready_at"] is not None
                        or row["expires_at"] is not None
                    ):
                        raise ValueError("missing accepted manifest")
                    continue
                if job["state"] not in {"SUCCEEDED", "CANCELLED"}:
                    raise ValueError("manifest associated with unfinished task")
                if (
                    any(
                        type(row[k]) not in {int, float} or not math.isfinite(row[k])
                        for k in ("ready_at", "expires_at")
                    )
                    or row["expires_at"] < row["ready_at"]
                ):
                    raise ValueError("invalid preparation timestamps")
                if (
                    ref != f"ingest-manifests/{row['preparation_id']}-{row['manifest_hash']}.json"
                    or ref not in files
                    or "\\" in ref
                    or ":" in ref
                    or any(p in {"", ".", ".."} for p in ref.split("/"))
                ):
                    raise ValueError("unsafe or missing manifest")
                for field in ("selection", "limits"):
                    row[field] = json.loads(row[field + "_json"])
                row["root_identity"] = json.loads(row["root_identity"])
                with (root / ref).open("rb") as stream:
                    raw_manifest = stream.read(manifest_limit(row) + 1)
                if len(raw_manifest) > manifest_limit(row):
                    raise ValueError("scope manifest exceeds budget")
                validate_manifest(json.loads(raw_manifest), row)
                if row["accepted_batch_id"]:
                    batch = db.execute(
                        "SELECT * FROM ingest_batches WHERE batch_id=?", (row["accepted_batch_id"],)
                    ).fetchone()
                    if (
                        not batch
                        or batch["preparation_id"] != row["preparation_id"]
                        or batch["input_manifest_ref"] != ref
                        or batch["input_manifest_hash"] != row["manifest_hash"]
                    ):
                        raise ValueError("broken accepted scope")
            if db.execute("""SELECT 1 FROM ingest_batches b JOIN ingest_preparations p USING(preparation_id)
                             WHERE p.accepted_batch_id IS NOT b.batch_id LIMIT 1""").fetchone():
                raise ValueError("orphan batch")
    except (OSError, ValueError, KeyError, TypeError, sqlite3.DatabaseError, PVIError) as exc:
        raise PVIError("BACKUP_CORRUPT", "Scope manifest or batch reference is corrupt", 409) from exc


def _validate_scope_execution(database_path, root):
    from pvi_core.kernel.ingest_manifest import manifest_limit
    from pvi_core.kernel.ingest_results import validate_decode_limits, validate_result

    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            version = int(
                db.execute("SELECT version_num FROM alembic_version").fetchone()[0].split("_", 1)[0]
            )
            if version < 19:
                return
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"ingest_attempts", "ingest_items", "ingest_item_history", "ingest_results"} <= tables:
                raise ValueError("missing execution tables")
            triggers = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
            for table in ("ingest_results", "ingest_item_history", "ingest_attempts"):
                for operation in ("UPDATE", "DELETE"):
                    name = f"immutable_{table}_{operation.lower()}"
                    expected = f"CREATE TRIGGER {name} BEFORE {operation} ON {table} BEGIN SELECT RAISE(ABORT,'immutable ingest record'); END"
                    if triggers.get(name) != expected:
                        raise ValueError("missing execution immutability")
            for batch in db.execute("SELECT * FROM ingest_batches"):
                prep = db.execute(
                    "SELECT * FROM ingest_preparations WHERE preparation_id=?", (batch["preparation_id"],)
                ).fetchone()
                if not prep:
                    raise ValueError("batch preparation missing")
                if batch["result_id"]:
                    linked = db.execute(
                        "SELECT batch_id FROM ingest_results WHERE result_id=?", (batch["result_id"],)
                    ).fetchone()
                    if not linked or linked[0] != batch["batch_id"]:
                        raise ValueError("batch references a foreign or missing result")
                if batch["current_attempt_id"] is None:
                    if batch["state"] != "FAILED" or batch["error_code"] != "EXECUTION_RECORD_MISSING":
                        raise ValueError("batch execution missing")
                    continue
                attempt = db.execute(
                    "SELECT * FROM ingest_attempts WHERE attempt_id=?", (batch["current_attempt_id"],)
                ).fetchone()
                if not attempt or attempt["batch_id"] != batch["batch_id"]:
                    raise ValueError("current attempt mismatch")
                if batch["state"] in {"SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"}:
                    result = db.execute(
                        "SELECT * FROM ingest_results WHERE result_id=?", (batch["result_id"],)
                    ).fetchone()
                    if not result or result["attempt_id"] != attempt["attempt_id"]:
                        raise ValueError("terminal batch has no current result")
                    frozen_result = checked(result["data_json"], result["checksum"])
                    current_items = [
                        dict(r)
                        for r in db.execute(
                            "SELECT * FROM ingest_items WHERE batch_id=? ORDER BY item_id",
                            (batch["batch_id"],),
                        )
                    ]
                    if frozen_result["state"] != batch["state"] or frozen_result["items"] != current_items:
                        raise ValueError("terminal result differs from item ledger")
                limits = json.loads(prep["limits_json"])
                with (root / prep["manifest_ref"]).open("rb") as stream:
                    manifest = json.loads(stream.read(manifest_limit({"limits": limits}) + 1))
                ids = {item["manifest_item_id"] for item in manifest["items"]}
                expected_items, visited, cursor = {}, set(), batch["current_attempt_id"]
                while cursor is not None:
                    if cursor in visited:
                        raise ValueError("cyclic attempt chain")
                    visited.add(cursor)
                    current = db.execute(
                        "SELECT * FROM ingest_attempts WHERE attempt_id=?", (cursor,)
                    ).fetchone()
                    if not current or current["batch_id"] != batch["batch_id"]:
                        raise ValueError("cross-batch attempt chain")
                    for history in db.execute(
                        "SELECT * FROM ingest_item_history WHERE attempt_id=?", (cursor,)
                    ):
                        if history["item_id"] not in ids:
                            raise ValueError("history expands frozen manifest")
                        expected_items.setdefault(
                            history["item_id"], {"batch_id": batch["batch_id"], **dict(history)}
                        )
                    cursor = current["retry_of"]
                current_items = [
                    dict(r)
                    for r in db.execute(
                        "SELECT * FROM ingest_items WHERE batch_id=? ORDER BY item_id", (batch["batch_id"],)
                    )
                ]
                if current_items != [expected_items[key] for key in sorted(expected_items)]:
                    raise ValueError("item ledger differs from immutable history")
                for entry in db.execute(
                    "SELECT * FROM ingest_attempts WHERE batch_id=?", (batch["batch_id"],)
                ):
                    if entry["attempt_id"] not in visited:
                        raise ValueError("orphan attempt outside the current chain")
                    validate_decode_limits(json.loads(entry["decode_limits_json"]))
                    job = db.execute("SELECT * FROM jobs WHERE job_id=?", (entry["job_id"],)).fetchone()
                    payload = json.loads(job["payload_json"]) if job else None
                    if (
                        not job
                        or job["kind"] != "workflows.scoped_ingest"
                        or job["library_id"] != prep["library_id"]
                        or not isinstance(payload, dict)
                        or payload.get("batch_id") != batch["batch_id"]
                        or payload.get("payload_version") != 1
                    ):
                        raise ValueError("attempt job mismatch")
                    if entry["retry_of"]:
                        previous = db.execute(
                            "SELECT batch_id FROM ingest_attempts WHERE attempt_id=?", (entry["retry_of"],)
                        ).fetchone()
                        if not previous or previous[0] != batch["batch_id"]:
                            raise ValueError("retry scope changed")
                for item in db.execute("SELECT * FROM ingest_items WHERE batch_id=?", (batch["batch_id"],)):
                    history = db.execute(
                        "SELECT * FROM ingest_item_history WHERE attempt_id=? AND item_id=?",
                        (item["attempt_id"], item["item_id"]),
                    ).fetchone()
                    if (
                        item["item_id"] not in ids
                        or not history
                        or any(
                            history[k] != item[k]
                            for k in ("state", "asset_id", "sha256", "file_id", "error_code")
                        )
                    ):
                        raise ValueError("item history mismatch")
                for result in db.execute(
                    "SELECT * FROM ingest_results WHERE batch_id=?", (batch["batch_id"],)
                ):
                    owner = db.execute(
                        "SELECT * FROM ingest_attempts WHERE attempt_id=?", (result["attempt_id"],)
                    ).fetchone()
                    data = validate_result(dict(result), dict(batch), dict(owner), manifest)
                    snapshot_items, ancestor = {}, owner["attempt_id"]
                    while ancestor is not None:
                        parent = db.execute(
                            "SELECT * FROM ingest_attempts WHERE attempt_id=?", (ancestor,)
                        ).fetchone()
                        if ancestor not in visited or not parent or parent["batch_id"] != batch["batch_id"]:
                            raise ValueError("historical result has no valid lineage")
                        for event in db.execute(
                            "SELECT * FROM ingest_item_history WHERE attempt_id=?", (ancestor,)
                        ):
                            snapshot_items.setdefault(
                                event["item_id"], {"batch_id": batch["batch_id"], **dict(event)}
                            )
                        ancestor = parent["retry_of"]
                    if data["items"] != [snapshot_items[k] for k in sorted(snapshot_items)]:
                        raise ValueError("historical result omits or changes committed history")
                    owner_job = db.execute(
                        "SELECT state FROM jobs WHERE job_id=?", (owner["job_id"],)
                    ).fetchone()[0]
                    allowed_states = {
                        "SUCCEEDED": {"SUCCEEDED"},
                        "PARTIAL": {"PARTIAL"},
                        "FAILED": {"FAILED", "PARTIAL"},
                        "CANCELLED": {"CANCELLED", "PARTIAL"},
                    }
                    if data["state"] not in allowed_states.get(owner_job, set()):
                        raise ValueError("snapshot contradicts execution outcome")
                    for item in data["items"]:
                        history = db.execute(
                            "SELECT * FROM ingest_item_history WHERE attempt_id=? AND item_id=?",
                            (item["attempt_id"], item["item_id"]),
                        ).fetchone()
                        if not history or any(
                            history[k] != item[k]
                            for k in ("state", "asset_id", "sha256", "file_id", "error_code")
                        ):
                            raise ValueError("result references missing history")
    except (OSError, ValueError, TypeError, KeyError, sqlite3.DatabaseError, PVIError) as exc:
        raise PVIError(
            "BACKUP_CORRUPT", "Scoped execution references or result snapshot are corrupt", 409
        ) from exc


def _validate_ingest_handoffs(database_path):
    from pvi_core.kernel.ingest_handoff import requested_members, validate_handoff_status, validate_source_context

    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            version = int(
                db.execute("SELECT version_num FROM alembic_version").fetchone()[0].split("_", 1)[0]
            )
            if version < 20:
                return
            required = {
                "ingest_tag_intents",
                "ingest_handoffs",
                "ingest_handoff_groups",
                "ingest_handoff_publications",
            }
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not required <= tables:
                raise ValueError("handoff tables missing")
            triggers = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
            expected = {
                "immutable_ingest_intent": "CREATE TRIGGER immutable_ingest_intent BEFORE UPDATE OF batch_id,sequence,origin,context_json,checksum ON ingest_tag_intents BEGIN SELECT RAISE(ABORT,'immutable tagging intent'); END",
                "immutable_ingest_handoff": "CREATE TRIGGER immutable_ingest_handoff BEFORE UPDATE OF intent_id,result_id,pool_json,checksum ON ingest_handoffs BEGIN SELECT RAISE(ABORT,'immutable handoff input'); END",
            }
            for table in required:
                expected["keep_" + table] = (
                    f"CREATE TRIGGER keep_{table} BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT,'preserve handoff history'); END"
                )
            for table in ("ingest_handoff_groups", "ingest_handoff_publications"):
                expected["immutable_" + table] = (
                    f"CREATE TRIGGER immutable_{table} BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT,'immutable handoff reference'); END"
                )
            if any(triggers.get(k) != v for k, v in expected.items()):
                raise ValueError("handoff immutability missing")
            intents = {}
            for row in db.execute("SELECT * FROM ingest_tag_intents"):
                context = validate_source_context(checked(row["context_json"], row["checksum"]))
                if (
                    row["origin"] not in {"ON_ACCEPT", "EXPLICIT"}
                    or type(row["sequence"]) is not int
                    or row["sequence"] < 1
                    or row["cancel_requested"] not in (0, 1)
                ):
                    raise ValueError("invalid tagging intent metadata")
                if (
                    context["mode"] not in {"SOURCE_SET", "LEGACY_SINGLETON"}
                    or not 1 <= len(context["members"]) <= 2
                ):
                    raise ValueError("source context invalid")
                definition_row = db.execute(
                    "SELECT * FROM tag_source_sets WHERE source_set_id=?", (context["source_set_id"],)
                ).fetchone()
                if not definition_row:
                    raise ValueError("missing frozen source set")
                definition = checked(definition_row["definition_json"], definition_row["checksum"])
                if sorted(definition["members"], key=lambda m: m["source_id"]) != [
                    {"source_id": m["source_id"], "profile_id": m["profile_id"]}
                    for m in sorted(context["members"], key=lambda m: m["source_id"])
                ]:
                    raise ValueError("frozen source set membership changed")
                for member in context["members"]:
                    profile = db.execute(
                        "SELECT fingerprint FROM tag_prediction_profiles WHERE profile_id=?",
                        (member["profile_id"],),
                    ).fetchone()
                    link = db.execute(
                        "SELECT source_id FROM tag_profile_source_links WHERE profile_id=?",
                        (member["profile_id"],),
                    ).fetchone()
                    if (
                        not profile
                        or profile[0] != member["fingerprint"]
                        or not link
                        or link[0] != member["source_id"]
                    ):
                        raise ValueError("source binding changed")
                if row["current_handoff_id"]:
                    owner = db.execute(
                        "SELECT intent_id FROM ingest_handoffs WHERE handoff_id=?",
                        (row["current_handoff_id"],),
                    ).fetchone()
                    if not owner or owner[0] != row["intent_id"]:
                        raise ValueError("intent points across handoffs")
                intents[row["intent_id"]] = (dict(row), context)
            owned_runs = {}
            for h in db.execute("SELECT * FROM ingest_handoffs"):
                validate_handoff_status(h)
                intent, context = intents[h["intent_id"]]
                pool = checked(h["pool_json"], h["checksum"])
                result = db.execute(
                    "SELECT * FROM ingest_results WHERE result_id=?", (h["result_id"],)
                ).fetchone()
                if (
                    not result
                    or result["batch_id"] != intent["batch_id"]
                    or pool["batch_id"] != intent["batch_id"]
                    or pool["result_id"] != h["result_id"]
                    or pool["context_checksum"] != intent["checksum"]
                ):
                    raise ValueError("handoff input ownership")
                result_data = checked(result["data_json"], result["checksum"])
                expected_pool = sorted(
                    {
                        i["asset_id"]: {"asset_id": i["asset_id"], "sha256": i["sha256"]}
                        for i in result_data["items"]
                        if i["state"] == "SUCCEEDED"
                    }.values(),
                    key=lambda a: a["asset_id"],
                )
                combined = pool["eligible"] + [
                    {"asset_id": a["asset_id"], "sha256": a["sha256"]} for a in pool["excluded"]
                ]
                if (
                    pool["required"] != expected_pool
                    or sorted(combined, key=lambda a: a["asset_id"]) != expected_pool
                ):
                    raise ValueError("handoff scope expanded or omitted")
                for field, table, key in (
                    ("group_id", "ingest_handoff_groups", "group_id"),
                    ("publication_job_id", "ingest_handoff_publications", "job_id"),
                ):
                    if h[field]:
                        owner = db.execute(
                            f"SELECT handoff_id FROM {table} WHERE {key}=?", (h[field],)
                        ).fetchone()
                        if not owner or owner[0] != h["handoff_id"]:
                            raise ValueError("handoff reference mismatch")
                for link in db.execute(
                    "SELECT * FROM ingest_handoff_groups WHERE handoff_id=?", (h["handoff_id"],)
                ):
                    group = db.execute(
                        "SELECT * FROM tag_source_prediction_groups WHERE group_id=?", (link["group_id"],)
                    ).fetchone()
                    data = checked(group["data_json"], group["checksum"])
                    if (
                        data["source_set_id"] != context["source_set_id"]
                        or data["selection"].get("scope_handoff_id") != h["handoff_id"]
                        or data["selection"]["required"] != pool["eligible"]
                        or data["selection"].get("include_hidden") is not False
                        or data["selection"].get("library_ids") != []
                        or data.get("publication_context")
                        != {
                            "source_set_id": context["source_set_id"],
                            "activation_revision": context["activation_revision"],
                        }
                        or type(data["publication_context"]["activation_revision"]) is not int
                    ):
                        raise ValueError("group scope changed")
                    members = {m["source_id"]: m for m in requested_members(context)}
                    if len(data["members"]) != len(members) or {
                        m["source_id"] for m in data["members"]
                    } != set(members):
                        raise ValueError("group members changed")
                    for member in data["members"]:
                        if owned_runs.setdefault(member["run_id"], h["handoff_id"]) != h["handoff_id"]:
                            raise ValueError("run shared across handoffs")
                        run = db.execute(
                            "SELECT * FROM tag_prediction_runs WHERE run_id=?", (member["run_id"],)
                        ).fetchone()
                        job = db.execute("SELECT * FROM jobs WHERE job_id=?", (member["job_id"],)).fetchone()
                        frozen = checked(run["manifest_json"], run["checksum"])
                        bound = members[member["source_id"]]
                        expected_publication = {
                            "source_set_id": context["source_set_id"],
                            "activation_revision": context["activation_revision"],
                        }
                        if (
                            run["profile_id"] != bound["profile_id"]
                            or frozen.get("format_version") != 2
                            or frozen.get("publication_context") != expected_publication
                            or type(frozen["publication_context"]["activation_revision"]) is not int
                        ):
                            raise ValueError("run publication ownership changed")
                        if (
                            member["profile_id"] != bound["profile_id"]
                            or frozen["profile_id"] != bound["profile_id"]
                            or frozen["fingerprint"] != bound["fingerprint"]
                            or frozen.get("scope_handoff_id") != h["handoff_id"]
                            or frozen["assets"] != pool["eligible"]
                            or frozen["source_registry_revision"] != context["source_registry_revision"]
                            or not job
                            or job["kind"] != "workflows.tags.predict"
                            or json.loads(job["payload_json"]).get("run_id") != member["run_id"]
                        ):
                            raise ValueError("prediction ownership changed")
                for link in db.execute(
                    "SELECT * FROM ingest_handoff_publications WHERE handoff_id=?", (h["handoff_id"],)
                ):
                    job = db.execute("SELECT * FROM jobs WHERE job_id=?", (link["job_id"],)).fetchone()
                    if not job or job["kind"] not in {
                        "workflows.tags.project",
                        "workflows.tags.source_set_build",
                    }:
                        raise ValueError("publication ownership missing")
                    table = (
                        "tag_source_builds"
                        if job["kind"] == "workflows.tags.source_set_build"
                        else "tag_projection_builds"
                    )
                    build = db.execute(f"SELECT * FROM {table} WHERE job_id=?", (job["job_id"],)).fetchone()
                    frozen = checked(build["input_json"], build["checksum"])
                    if (
                        frozen.get("scope_handoff_id") != h["handoff_id"]
                        or frozen["activation_revision"] != context["activation_revision"]
                        or type(frozen["activation_revision"]) is not int
                        or frozen.get("activate") is not False
                    ):
                        raise ValueError("publication context changed")
                    if context["mode"] == "SOURCE_SET":
                        if (
                            job["kind"] != "workflows.tags.source_set_build"
                            or frozen.get("source_set_id") != context["source_set_id"]
                            or frozen.get("previous_source_set_id") != context["source_set_id"]
                            or frozen.get("source_registry_revision") != context["source_registry_revision"]
                            or frozen.get("deactivate") is not False
                            or sorted(frozen["members"], key=lambda m: m["source_id"])
                            != [
                                {"source_id": m["source_id"], "profile_id": m["profile_id"]}
                                for m in sorted(context["members"], key=lambda m: m["source_id"])
                            ]
                        ):
                            raise ValueError("source publication binding changed")
                    elif (
                        job["kind"] != "workflows.tags.project"
                        or frozen.get("previous_profile_id") != context["legacy_profile_id"]
                        or frozen["profile"]["profile_id"] != context["legacy_profile_id"]
                    ):
                        raise ValueError("legacy publication binding changed")
            # Validate the reverse edges too: deleting a forward pointer/link must not
            # turn a scope-owned group/run/build into an apparently ordinary job.
            group_links = dict(db.execute("SELECT group_id,handoff_id FROM ingest_handoff_groups"))
            for row in db.execute("SELECT * FROM tag_source_prediction_groups"):
                data = checked(row["data_json"], row["checksum"])
                hid = data["selection"].get("scope_handoff_id")
                if hid and group_links.get(row["group_id"]) != hid:
                    raise ValueError("orphan scoped group")
            for row in db.execute("SELECT * FROM tag_prediction_runs"):
                data = checked(row["manifest_json"], row["checksum"])
                hid = data.get("scope_handoff_id")
                if hid and owned_runs.get(row["run_id"]) != hid:
                    raise ValueError("orphan scoped run")
            publication_links = dict(db.execute("SELECT job_id,handoff_id FROM ingest_handoff_publications"))
            for table in ("tag_source_builds", "tag_projection_builds"):
                for row in db.execute(f"SELECT * FROM {table}"):
                    data = checked(row["input_json"], row["checksum"])
                    hid = data.get("scope_handoff_id")
                    if hid and publication_links.get(row["job_id"]) != hid:
                        raise ValueError("orphan scoped publication")
    except (OSError, ValueError, TypeError, KeyError, sqlite3.DatabaseError, PVIError) as exc:
        raise PVIError("BACKUP_CORRUPT", "入库标签交接或来源引用损坏", 409) from exc


def _validate_organization(database_path):
    from pvi_core.kernel.organization import validate_history

    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            version = int(
                db.execute("SELECT version_num FROM alembic_version").fetchone()[0].split("_", 1)[0]
            )
            if version < 21:
                return
            expected = {
                "immutable_asset_organization": "CREATE TRIGGER immutable_asset_organization BEFORE UPDATE ON asset_organization_events BEGIN SELECT RAISE(ABORT,'immutable organization event'); END",
                "keep_asset_organization": "CREATE TRIGGER keep_asset_organization BEFORE DELETE ON asset_organization_events BEGIN SELECT RAISE(ABORT,'preserve organization history'); END",
            }
            triggers = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
            if any(triggers.get(k) != v for k, v in expected.items()):
                raise ValueError("organization immutability missing")
            validate_history(db.execute("SELECT * FROM asset_organization_events ORDER BY asset_id,revision"))
            rev = db.execute("SELECT value FROM revisions WHERE name='asset_user'").fetchone()
            count = db.execute("SELECT count(*) FROM asset_organization_events").fetchone()[0]
            if not rev or rev[0] != count:
                raise ValueError("organization watermark mismatch")
    except (ValueError, TypeError, KeyError, sqlite3.DatabaseError, PVIError) as exc:
        raise PVIError("BACKUP_CORRUPT", "收藏备注历史或引用损坏", 409) from exc


def _validate_fixed_selections(database_path):
    from pvi_core.assets.public import validate_selection_input
    from pvi_core.kernel.fixed_selection import MAX_SNAPSHOT_BYTES, SELECTION_KIND, validate_snapshot

    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            version = int(
                db.execute("SELECT version_num FROM alembic_version").fetchone()[0].split("_", 1)[0]
            )
            if version < 22:
                present = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if (
                    present & {"asset_selections", "asset_selection_snapshots"}
                    or db.execute("SELECT 1 FROM jobs WHERE kind=?", (SELECTION_KIND,)).fetchone()
                ):
                    raise ValueError("fixed selection records under an old schema marker")
                return
            expected = {
                "immutable_selection_input": "CREATE TRIGGER immutable_selection_input BEFORE UPDATE OF selection_id,input_json,input_checksum,job_id,created_at ON asset_selections BEGIN SELECT RAISE(ABORT,'immutable selection input'); END",
                "keep_selection_input": "CREATE TRIGGER keep_selection_input BEFORE DELETE ON asset_selections BEGIN SELECT RAISE(ABORT,'preserve selection input'); END",
                "immutable_selection_snapshot": "CREATE TRIGGER immutable_selection_snapshot BEFORE UPDATE ON asset_selection_snapshots BEGIN SELECT RAISE(ABORT,'immutable selection snapshot'); END",
                "keep_selection_snapshot": "CREATE TRIGGER keep_selection_snapshot BEFORE DELETE ON asset_selection_snapshots BEGIN SELECT RAISE(ABORT,'preserve selection snapshot'); END",
            }
            triggers = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
            if any(triggers.get(k) != v for k, v in expected.items()):
                raise ValueError("selection immutability missing")
            store_row = db.execute("SELECT value FROM app_state WHERE name='local_user_id'").fetchone()
            revisions = dict(db.execute("SELECT name,value FROM revisions"))
            jobs = {r["job_id"]: r for r in db.execute("SELECT * FROM jobs WHERE kind=?", (SELECTION_KIND,))}
            bound = set()
            for row in db.execute("SELECT * FROM asset_selections"):
                if not isinstance(row["selection_id"], str) or not 0 < len(row["selection_id"]) <= 128:
                    raise ValueError("invalid selection identity")
                if (
                    type(row["revision"]) is not int
                    or row["revision"] < 1
                    or row["cancel_requested"] not in (0, 1)
                ):
                    raise ValueError("selection control invalid")
                if not isinstance(row["input_json"], str) or len(row["input_json"].encode()) > 2 * 1024**2:
                    raise ValueError("selection input too large")
                data = validate_selection_input(checked(row["input_json"], row["input_checksum"]))
                if data["selection_schema_version"] == 2:
                    if version < 24:
                        raise ValueError("member selection under old schema")
                    continue
                if (
                    not store_row
                    or data["expected_store_id"] != store_row[0]
                    or data["expected_catalog_revision"] > revisions["catalog"]
                    or data["expected_asset_user_revision"] > revisions["asset_user"]
                ):
                    raise ValueError("selection context mismatch")
                for lid in data["query"]["library_ids"]:
                    if not db.execute("SELECT 1 FROM libraries WHERE library_id=?", (lid,)).fetchone():
                        raise ValueError("selection library missing")
                job = jobs.get(row["job_id"])
                if not job or row["job_id"] in bound:
                    raise ValueError("selection job ownership")
                payload = json.loads(job["payload_json"])
                checkpoint = json.loads(job["checkpoint_json"])
                error = json.loads(job["error_json"]) if job["error_json"] else None
                if (
                    not isinstance(payload, dict)
                    or not isinstance(checkpoint, dict)
                    or (error is not None and not isinstance(error, dict))
                ):
                    raise ValueError("invalid selection job records")
                if (
                    payload != {"payload_version": 1, "selection_id": row["selection_id"]}
                    or type(payload["payload_version"]) is not int
                ):
                    raise ValueError("selection job payload")
                bound.add(row["job_id"])
                snap = db.execute(
                    "SELECT * FROM asset_selection_snapshots WHERE selection_id=?", (row["selection_id"],)
                ).fetchone()
                if not snap:
                    if job["state"] == "SUCCEEDED":
                        raise ValueError("successful selection lacks snapshot")
                    continue
                if (
                    not isinstance(snap["data_json"], str)
                    or len(snap["data_json"].encode()) > MAX_SNAPSHOT_BYTES
                ):
                    raise ValueError("snapshot too large")
                value = validate_snapshot(
                    checked(snap["data_json"], snap["checksum"]),
                    row["selection_id"],
                    data,
                    row["input_checksum"],
                )
                if (
                    job["state"] != "SUCCEEDED"
                    or job["cancel_requested"]
                    or checkpoint.get("snapshot_checksum") != snap["checksum"]
                    or any(
                        type(checkpoint.get(k)) is not int or checkpoint[k] != len(value["items"])
                        for k in ("processed", "total")
                    )
                    or snap["item_count"] != len(value["items"])
                    or snap["ready_at"] != value["ready_at"]
                    or snap["expires_at"] != value["expires_at"]
                ):
                    raise ValueError("snapshot outcome mismatch")
                for item in value["items"]:
                    asset = db.execute(
                        "SELECT sha256 FROM assets WHERE asset_id=?", (item["asset_id"],)
                    ).fetchone()
                    file = db.execute(
                        "SELECT revision,asset_id,library_id FROM asset_files WHERE file_id=?",
                        (item["file_id"],),
                    ).fetchone()
                    library = db.execute(
                        "SELECT revision FROM libraries WHERE library_id=?", (item["library_id"],)
                    ).fetchone()
                    if (
                        not asset
                        or asset[0] != item["sha256"]
                        or not file
                        or file[0] < item["file_revision"]
                        or (
                            file[0] == item["file_revision"]
                            and (file[1], file[2]) != (item["asset_id"], item["library_id"])
                        )
                        or not library
                        or library[0] < item["library_revision"]
                    ):
                        raise ValueError("snapshot reference missing")
                    if item["organization_revision"] > data["expected_asset_user_revision"]:
                        raise ValueError("future organization revision")
                    if item["organization_event_id"]:
                        event = db.execute(
                            "SELECT asset_id,revision FROM asset_organization_events WHERE event_id=?",
                            (item["organization_event_id"],),
                        ).fetchone()
                        if not event or tuple(event) != (item["asset_id"], item["organization_revision"]):
                            raise ValueError("snapshot organization ownership")
            if bound != set(jobs):
                raise ValueError("orphan selection job")
            if db.execute(
                "SELECT 1 FROM asset_selection_snapshots s LEFT JOIN asset_selections a USING(selection_id) WHERE a.selection_id IS NULL"
            ).fetchone():
                raise ValueError("orphan snapshot")
    except (ValueError, TypeError, KeyError, OverflowError, sqlite3.DatabaseError, PVIError) as exc:
        raise PVIError("BACKUP_CORRUPT", "固定选择输入、快照或任务引用损坏", 409) from exc


def validate_persistent_formats(database_path, root, files):
    from pvi_core.platform.adapters.batch_backup import validate_organization_batches
    from pvi_core.platform.adapters.device_backup import validate_device_runs
    from pvi_core.platform.adapters.manual_backup import validate_manual_albums
    from pvi_core.platform.adapters.selection_usage_backup import validate_selection_owners

    _validate_organization(database_path)
    _validate_fixed_selections(database_path)
    _validate_member_selections(database_path)
    validate_selection_owners(database_path)
    validate_manual_albums(database_path)
    validate_organization_batches(database_path)
    _validate_scope_manifests(database_path, root, files)
    _validate_scope_execution(database_path, root)
    _validate_ingest_handoffs(database_path)
    requires_input_reader = _validate_prediction_outputs(database_path, root, files)
    validate_device_runs(database_path)
    for ref, digest in _people_ann_files(database_path).items():
        if files.get(ref) != digest:
            raise PVIError("BACKUP_CORRUPT", "人物候选索引文件缺失或摘要不一致", 409)
    for ref, digest in _source_postings_files(database_path).items():
        if files.get(ref) != digest:
            raise PVIError("BACKUP_CORRUPT", "来源倒排索引文件缺失或摘要不一致", 409)
    for ref, digest in _source_input_files(database_path).items():
        if files.get(ref) != digest:
            raise PVIError("BACKUP_CORRUPT", "冻结来源输入文件缺失或摘要不一致", 409)
    for validator in DATABASE_VALIDATORS.values():
        validator(database_path)
    return requires_input_reader


def _requires_confirmed_reader(database_path):
    """A storage-format requirement, independent of enabled compute modules."""
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tag_source_builds'"
        ).fetchone():
            return False
        return any(
            json.loads(row[0]).get("build_version") == "source-publication-v2"
            for row in db.execute("SELECT input_json FROM tag_source_builds")
        )


def _has_row_progress(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='tag_source_progress'").fetchone():
            return False
        return bool(db.execute("SELECT 1 FROM tag_source_builds WHERE chunks_json=? LIMIT 1",
                               (source_checkpoints.MARK,)).fetchone())


def _required_formats(version):
    formats = {"source_publication_build": ["source-publication-v1", "source-publication-v2"]}
    if version >= 3:
        formats["asset_rendition_job"] = ["asset-rendition-v1", "asset-rendition-backfill-v1"]
    if version >= 4:
        formats["prediction_output"] = ["tag-prediction-v1", "tag-prediction-v2"]
    if version >= 5:
        formats["smart_album_definition"] = ["smart-album-v1", "smart-album-v2", "smart-album-v3"]
    if version >= 6:
        formats["prediction_output"].append("tag-prediction-v3")
        formats["execution_recipe"] = ["model-execution-recipe-v1"]
    if version >= 7:
        formats["prediction_storage"] = ["tag-prediction-pack-v1"]
    if version >= 8:
        formats["prediction_storage"].append("tag-prediction-frame-v1")
        formats["thumbnail_storage"] = ["png", "lossless-webp"]
    if version >= 9:
        formats["source_chunk_storage"] = ["stable-v1", "retired-scoped-input-v1"]
    if version >= 10:
        formats["source_input_page_storage"] = [PAGE_CODEC]
    if version >= 11:
        formats["source_input_page_storage"].append(SHARED_PAGE_CODEC)
    if version >= 12:
        formats["source_build_progress"] = ["ordinal-v1"]
    return formats


def _manifest_revision(manifest):
    version = manifest.get("format_version")
    if type(version) is not int or not 1 <= version <= 12:
        raise PVIError("BACKUP_INCOMPATIBLE", "不支持此备份清单版本", 409)
    schema = manifest.get("schema")
    if version >= 2:
        if (
            not isinstance(schema, dict)
            or set(schema) != {"database_revision", "required_formats"}
            or schema["required_formats"] != _required_formats(version)
        ):
            raise PVIError("BACKUP_INCOMPATIBLE", "备份要求不支持的持久格式 reader", 409)
        schema = schema["database_revision"]
    if not isinstance(schema, str):
        raise PVIError("BACKUP_INCOMPATIBLE", "不支持此备份数据库版本", 409)
    return schema


def _requires_stable_source_reader(database_path):
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='tag_source_chunks'").fetchone():
            return False
        return bool(db.execute("""SELECT 1 FROM tag_projections
            WHERE json_extract(data_json,'$.chunk_storage')='stable-v1'
            UNION ALL SELECT 1 FROM tag_source_builds WHERE state='RETIRED'
            UNION ALL SELECT 1 FROM tag_source_chunks
                WHERE substr(data_json,-24) LIKE '%"storage":"stable-v1"}'
            LIMIT 1""").fetchone())


def _requires_source_input_page_codec(database_path):
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='tag_source_input_pages'").fetchone():
            return False
        return bool(db.execute(
            "SELECT 1 FROM tag_source_input_pages WHERE typeof(data_json)='blob' LIMIT 1"
        ).fetchone())


def _requires_shared_source_pages(database_path):
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='tag_source_input_blobs'").fetchone():
            return False
        return bool(db.execute("SELECT 1 FROM tag_source_input_blobs LIMIT 1").fetchone())


def _requires_rendition_reader(database_path):
    from pvi_core.kernel.rendition_jobs import KIND, validate_payload

    found = False
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
        owner = db.execute("SELECT value FROM app_state WHERE name='local_user_id'").fetchone()
        for (raw,) in db.execute("SELECT payload_json FROM jobs WHERE kind=?", (KIND,)):
            try:
                value = validate_payload(json.loads(raw))
                if not owner or value["store_id"] != owner[0]:
                    raise ValueError("foreign rendition task")
            except (ValueError, TypeError, KeyError, PVIError) as exc:
                raise PVIError("BACKUP_INCOMPATIBLE", "不支持或损坏的预览任务格式", 409) from exc
            if value["input_version"] == "asset-rendition-backfill-v1":
                from pvi_core.kernel.tag_types import checksum

                row = db.execute(
                    "SELECT input_json FROM asset_selections WHERE selection_id=?", (value["selection_id"],)
                ).fetchone()
                snap = db.execute(
                    "SELECT data_json,checksum FROM asset_selection_snapshots WHERE selection_id=?",
                    (value["selection_id"],),
                ).fetchone()
                if (
                    not row
                    or not snap
                    or json.loads(row[0]).get("selection_schema_version") != 1
                    or json.loads(row[0]).get("expected_store_id") != value["store_id"]
                    or snap[1] != value["snapshot_checksum"]
                    or checksum(json.loads(snap[0])) != snap[1]
                ):
                    raise PVIError("BACKUP_INCOMPATIBLE", "预览回填引用快照无效", 409)
            found = True
    return found


def _backup_file_digest(path: Path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _copy_backup_thumbnail(data_dir, destination, files, ref):
    original = data_dir / "thumbnails" / ref
    if has_link(original):
        raise PVIError("INVALID_ARTIFACT_PATH", "Unsafe thumbnail path", 409)
    src = original.resolve()
    if not src.is_relative_to((data_dir / "thumbnails").resolve()):
        raise PVIError("INVALID_ARTIFACT_PATH", "Unsafe thumbnail reference", 409)
    if not src.is_file():
        return  # Rebuildable cache can be absent.
    relative = "thumbnails/" + ref
    dst = destination / relative
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    files[relative] = _backup_file_digest(dst)


def backup(store, data_dir: Path, destination: Path, *, locked=False):
    data_dir, destination = _maintenance_path(data_dir), _maintenance_path(destination)
    if destination.exists() or destination.is_relative_to(data_dir) or data_dir.is_relative_to(destination):
        raise PVIError("INVALID_BACKUP_TARGET", "Use a new backup directory outside data_dir", 422)
    with ExitStack() as locks:
        if not locked:
            locks.enter_context(FileLock(str(data_dir / "app.lock"), timeout=0))
            locks.enter_context(FileLock(str(data_dir / "runtime" / "worker.lock"), timeout=0))
            locks.enter_context(FileLock(str(data_dir / "runtime" / "model-gpu.lock"), timeout=0))
        store.check_schema(allow_old=True)
        destination.mkdir(parents=True)
        locks.enter_context(directory_guard(destination))
        if any(destination.iterdir()):
            raise PVIError("INVALID_BACKUP_TARGET", "Backup target changed before publication", 409)
        with (
            closing(sqlite3.connect(store.path)) as src,
            closing(sqlite3.connect(destination / "pvi.sqlite3")) as dst,
        ):
            src.backup(dst)
        files = {"pvi.sqlite3": _backup_file_digest(destination / "pvi.sqlite3")}
        with closing(sqlite3.connect(destination / "pvi.sqlite3")) as snapshot:
            refs = snapshot.execute("SELECT DISTINCT thumbnail_ref FROM assets WHERE thumbnail_ref IS NOT NULL")
            for (ref,) in refs:
                _copy_backup_thumbnail(data_dir, destination, files, ref)
        pack_directories = _referenced_pack_directories(destination / "pvi.sqlite3")
        people_ann_files = _people_ann_files(destination / "pvi.sqlite3")
        source_postings_files = _source_postings_files(destination / "pvi.sqlite3")
        source_input_files = _source_input_files(destination / "pvi.sqlite3")
        for directory in ("embeddings", "indexes", "tag-predictions", "ingest-manifests"):
            root = data_dir / directory
            if has_link(root):
                raise PVIError("INVALID_ARTIFACT_PATH", "Unsafe artifact directory", 409)
            for src in root.rglob("*"):
                if has_link(src):
                    raise PVIError("INVALID_ARTIFACT_PATH", "Unsafe artifact path", 409)
                if not src.is_file():
                    continue
                if directory in {"tag-predictions", "ingest-manifests"} and src.suffix == ".tmp":
                    continue  # Uncommitted output from an interrupted writer is not a backup artifact.
                if not src.resolve().is_relative_to(root.resolve()):
                    raise PVIError("INVALID_ARTIFACT_PATH", "Unsafe artifact path", 409)
                relative = src.relative_to(data_dir).as_posix()
                if relative.startswith(PEOPLE_ANN_ROOT + "/") and relative not in people_ann_files:
                    continue
                if relative.startswith(SOURCE_POSTINGS_ROOT + "/") and relative not in source_postings_files:
                    continue
                if relative.startswith(SOURCE_INPUT_ROOT + "/") and relative not in source_input_files:
                    continue
                if relative.startswith(PACK_ROOT + "/") and (
                    not PACK_MEMBER.fullmatch(relative) or relative.rsplit("/", 1)[0] not in pack_directories
                ):
                    continue
                dst = destination / relative
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                files[relative] = _backup_file_digest(dst)
        requires_v4 = validate_persistent_formats(destination / "pvi.sqlite3", destination, files)
        requires_v2 = _requires_confirmed_reader(destination / "pvi.sqlite3")
        requires_v3 = _requires_rendition_reader(destination / "pvi.sqlite3")
        requires_v5 = requires_mixed_album_reader(destination / "pvi.sqlite3")
        requires_v6 = _requires_recipe_reader(destination / "pvi.sqlite3")
        requires_v7 = bool(pack_directories)
        version = max(
            1, 2 * requires_v2, 3 * requires_v3, 4 * requires_v4, 5 * requires_v5, 6 * requires_v6, 7 * requires_v7
        )
        if any(FRAME_REF.fullmatch(ref) or ref.endswith(".webp") for ref in files):
            version = max(version, 8)
        if _requires_stable_source_reader(destination / "pvi.sqlite3"):
            version = max(version, 9)
        if _requires_source_input_page_codec(destination / "pvi.sqlite3"):
            version = max(version, 10)
        if _requires_shared_source_pages(destination / "pvi.sqlite3"):
            version = max(version, 11)
        if _has_row_progress(destination / "pvi.sqlite3"):
            version = 12
        schema = (
            {
                "database_revision": store.schema_version(),
                "required_formats": _required_formats(version),
            }
            if version >= 2
            else store.schema_version()
        )
        (destination / "manifest.json").write_text(
            json.dumps(
                {
                    "format_version": version,
                    "schema": schema,
                    "files": files,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    return {"backup": str(destination), "file_count": len(files)}


def inspect_backup(source: Path):
    """Validate every registered byte and persistent contract without creating a restore target."""
    source = _maintenance_path(source)
    try:
        manifest = json.loads(_maintenance_path(source / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PVIError("BACKUP_CORRUPT", "Backup manifest cannot be read", 409) from exc
    if (
        not isinstance(manifest, dict)
        or not isinstance(manifest.get("files"), dict)
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in manifest["files"].items())
    ):
        raise PVIError("BACKUP_CORRUPT", "Backup manifest has invalid fields", 409)
    database_revision = _manifest_revision(manifest)
    if database_revision not in {
        "0001_foundation",
        "0002_visual_search",
        "0003_annotations",
        "0004_annotation_workbench",
        "0005_evaluation_reports",
        "0006_retrieval_plans",
        "0007_sealed_access",
        "0008_sealed_collection",
        "0009_sealed_execution",
        "0010_auto_tags",
        "0011_tag_projections",
        "0012_collections",
        "0013_tag_review",
        "0014_model_sources",
        "0015_source_publication",
        "0016_source_corrections",
        "0017_read_integrity",
        "0018_scoped_preparations",
        "0019_scoped_execution",
        "0020_ingest_handoffs",
        "0021_asset_organization",
        "0022_fixed_selections",
        "0023_organization_batches",
        "0024_manual_albums",
        "0025_execution_recipes",
        "0026_device_fallback",
        "0027_user_tag_aliases",
        "0028_people",
        "0029_collection_lifecycle",
        "0030_capacity_browse",
        "0031_source_input_pages",
        "0032_people_ann_changes",
        "0033_source_input_revision",
        "0034_source_input_artifact",
        "0035_source_input_page_codec",
        SHARED_PAGE_REVISION,
        source_checkpoints.REVISION,
    }:
        raise PVIError("BACKUP_INCOMPATIBLE", "Unsupported backup schema", 409)
    for ref, checksum in manifest["files"].items():
        if "\\" in ref or ":" in ref or any(part in {"", ".", ".."} for part in ref.split("/")):
            raise PVIError("BACKUP_CORRUPT", "Backup paths must be canonical relative paths", 409)
        if (
            ref != "pvi.sqlite3"
            and not (ref.startswith("thumbnails/") and ref.endswith(".png"))
            and not (manifest["format_version"] >= 8 and ref.startswith("thumbnails/") and ref.endswith(".webp"))
            and not (manifest["format_version"] >= 8 and FRAME_REF.fullmatch(ref))
            and not (manifest["format_version"] >= 7 and PACK_MEMBER.fullmatch(ref))
            and not PEOPLE_ANN_ARTIFACT.fullmatch(ref)
            and not POSTINGS_FILE.fullmatch(ref)
            and not SOURCE_INPUT_ARTIFACT.fullmatch(ref)
            and not (
                ref.startswith(("embeddings/", "indexes/", "tag-predictions/", "ingest-manifests/"))
                and ref.endswith((".npy", ".json"))
            )
        ):
            raise PVIError("BACKUP_CORRUPT", "Unexpected file category in backup", 409)
        original = source / ref
        p = original.resolve()
        if (
            not p.is_relative_to(source)
            or original.is_symlink()
            or not p.is_file()
            or _backup_file_digest(p) != checksum
        ):
            raise PVIError("BACKUP_CORRUPT", "Backup path or checksum is invalid", 409)
    if "pvi.sqlite3" not in manifest["files"]:
        raise PVIError("BACKUP_CORRUPT", "Database missing from manifest", 409)
    try:
        with closing(sqlite3.connect((source / "pvi.sqlite3").as_uri() + "?mode=ro", uri=True)) as database:
            if (
                database.execute("PRAGMA quick_check").fetchone() != ("ok",)
                or database.execute("PRAGMA foreign_key_check").fetchall()
            ):
                raise PVIError("BACKUP_CORRUPT", "Backup database integrity failed", 409)
            actual = database.execute("SELECT version_num FROM alembic_version").fetchone()
            if actual != (database_revision,):
                raise PVIError("BACKUP_INCOMPATIBLE", "Database schema does not match backup manifest", 409)
    except sqlite3.DatabaseError as exc:
        raise PVIError("BACKUP_CORRUPT", "Backup database cannot be read", 409) from exc
    requires_v4 = validate_persistent_formats(source / "pvi.sqlite3", source, manifest["files"])
    version = manifest["format_version"]
    if _requires_confirmed_reader(source / "pvi.sqlite3") and version < 2:
        raise PVIError("BACKUP_INCOMPATIBLE", "初始化v2数据需要备份清单v2；禁止伪装成旧备份", 409)
    if _requires_rendition_reader(source / "pvi.sqlite3") and version < 3:
        raise PVIError("BACKUP_INCOMPATIBLE", "预览任务需要备份清单v3，禁止伪装旧备份", 409)
    if requires_v4 and version < 4:
        raise PVIError("BACKUP_INCOMPATIBLE", "模型输入证据需要备份清单v4，禁止伪装旧备份", 409)
    if requires_mixed_album_reader(source / "pvi.sqlite3") and version < 5:
        raise PVIError("BACKUP_INCOMPATIBLE", "混合查询相册需要备份清单v5，禁止伪装旧备份", 409)
    if _requires_recipe_reader(source / "pvi.sqlite3") and version < 6:
        raise PVIError("BACKUP_INCOMPATIBLE", "执行配方需要备份清单v6，禁止伪装旧备份", 409)
    if _requires_stable_source_reader(source / "pvi.sqlite3") and version < 9:
        raise PVIError("BACKUP_INCOMPATIBLE", "来源分块需要备份清单 v9。", 409)
    if _requires_source_input_page_codec(source / "pvi.sqlite3") and (
        version < 10 or database_revision < "0035_source_input_page_codec"
    ):
        raise PVIError("BACKUP_INCOMPATIBLE", "压缩冻结输入页需要备份清单 v10 和相容的数据库版本。", 409)
    if _requires_shared_source_pages(source / "pvi.sqlite3") and (
        version < 11 or database_revision < SHARED_PAGE_REVISION
    ):
        raise PVIError("BACKUP_INCOMPATIBLE", "共享冻结输入页需要备份清单 v11 和相容的数据库版本。", 409)
    if _referenced_pack_directories(source / "pvi.sqlite3") and version < 7:
        raise PVIError("BACKUP_INCOMPATIBLE", "预测分片需要备份清单 v7，不能用旧版备份读取", 409)
    if (version >= 12 and database_revision < source_checkpoints.REVISION
            or _has_row_progress(source / "pvi.sqlite3") and version < 12):
        raise PVIError("BACKUP_INCOMPATIBLE", "分行检查点需要 v12 备份读取器。", 409)
    return manifest, database_revision


def restore(source: Path, target: Path):
    source, target = _maintenance_path(source), _maintenance_path(target)
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise PVIError(
            "RESTORE_TARGET_NOT_EMPTY",
            "Restore only into an empty/new data_dir; existing data is never deleted",
            409,
        )
    if source.is_relative_to(target) or target.is_relative_to(source):
        raise PVIError("INVALID_RESTORE_TARGET", "Backup and data_dir must be separate", 422)
    manifest, _ = inspect_backup(source)
    target.mkdir(parents=True, exist_ok=True)
    with directory_guard(target), FileLock(str(target / "app.lock"), timeout=0):
        if any(p.name != "app.lock" for p in target.iterdir()):
            raise PVIError("RESTORE_TARGET_NOT_EMPTY", "Restore target was modified concurrently", 409)
        for name in ("runtime", "staging", "config", "db", "thumbnails"):
            (target / name).mkdir(exist_ok=True)
        for ref in manifest["files"]:
            # Publish the database only after every copied byte matches the manifest.
            dest = target / ("staging/restore.sqlite3" if ref == "pvi.sqlite3" else ref)
            if not dest.resolve().is_relative_to(target):
                raise PVIError("BACKUP_CORRUPT", "Invalid restore path", 409)
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(source / ref, dest)
                if _backup_file_digest(dest) != manifest["files"][ref]:
                    raise PVIError(
                        "RESTORE_INCOMPLETE",
                        "Copied backup changed or is corrupt; retry into a new empty target.",
                        409,
                    )
            except OSError as exc:
                raise PVIError(
                    "RESTORE_INCOMPLETE",
                    "Restore copy failed; original data and backup are unchanged. Retry into a new empty target after resolving storage errors.",
                    507,
                ) from exc
        try:
            (target / "staging/restore.sqlite3").replace(target / "db/pvi.sqlite3")
        except OSError as exc:
            raise PVIError("RESTORE_INCOMPLETE", "Restored database could not be published", 507) from exc
    return {"restored": str(target), "file_count": len(manifest["files"])}


def gc_thumbnails(store, data_dir: Path, apply=False):
    with (
        FileLock(str(data_dir / "app.lock"), timeout=0),
        FileLock(str(data_dir / "runtime" / "worker.lock"), timeout=0),
        FileLock(str(data_dir / "runtime" / "model-gpu.lock"), timeout=0),
    ):
        with store.read() as tx:
            refs = set(
                tx.connection.execute(
                    text("SELECT thumbnail_ref FROM assets WHERE thumbnail_ref IS NOT NULL")
                ).scalars()
            )
        root = (data_dir / "thumbnails").resolve()
        orphaned = [p for p in root.rglob("*") if p.is_file() and p.suffix in {".png", ".webp"}
                    and p.relative_to(root).as_posix() not in refs]
        if apply:
            for path in orphaned:
                if path.resolve().is_relative_to(root) and not path.is_symlink():
                    path.unlink()  # Individual checked cache file; never recurse-delete directories.
        return {
            "dry_run": not apply,
            "orphaned_thumbnails": len(orphaned),
            "deleted": len(orphaned) if apply else 0,
        }


def _validate_member_selections(database_path):
    from pvi_core.assets.public import validate_selection_input
    from pvi_core.kernel.fixed_selection import MAX_SNAPSHOT_BYTES, validate_snapshot

    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            version = int(
                db.execute("SELECT version_num FROM alembic_version").fetchone()[0].split("_", 1)[0]
            )
            jobs = {
                r["job_id"]: r
                for r in db.execute("SELECT * FROM jobs WHERE kind='assets.member_selection_prepare'")
            }
            if version < 22:
                if jobs:
                    raise ValueError("future member selection job")
                return
            rows = []
            for r in db.execute("SELECT * FROM asset_selections"):
                data = validate_selection_input(checked(r["input_json"], r["input_checksum"]))
                if data["selection_schema_version"] == 2:
                    rows.append((r, data))
            if version < 24:
                if rows or jobs:
                    raise ValueError("future member selections")
                return
            local = db.execute("SELECT value FROM app_state WHERE name='local_user_id'").fetchone()[0]
            catalog = db.execute("SELECT value FROM revisions WHERE name='catalog'").fetchone()[0]
            bound = set()
            for row, data in rows:
                album = db.execute(
                    "SELECT revision FROM manual_albums WHERE album_id=?", (data["album_id"],)
                ).fetchone()
                if (
                    data["expected_store_id"] != local
                    or data["expected_catalog_revision"] > catalog
                    or not album
                    or album[0] < data["expected_album_revision"]
                ):
                    raise ValueError("member context")
                job = jobs.get(row["job_id"])
                if not job or row["job_id"] in bound:
                    raise ValueError("member job ownership")
                payload = json.loads(job["payload_json"])
                checkpoint = json.loads(job["checkpoint_json"])
                error = json.loads(job["error_json"]) if job["error_json"] else None
                if (
                    not isinstance(payload, dict)
                    or type(payload.get("payload_version")) is not int
                    or payload != {"payload_version": 1, "selection_id": row["selection_id"]}
                    or not isinstance(checkpoint, dict)
                    or (error is not None and not isinstance(error, dict))
                ):
                    raise ValueError("member job format")
                bound.add(row["job_id"])
                snap = db.execute(
                    "SELECT * FROM asset_selection_snapshots WHERE selection_id=?", (row["selection_id"],)
                ).fetchone()
                if not snap:
                    if job["state"] == "SUCCEEDED":
                        raise ValueError("missing member snapshot")
                    continue
                if len(snap["data_json"].encode()) > MAX_SNAPSHOT_BYTES:
                    raise ValueError("member snapshot size")
                value = validate_snapshot(
                    checked(snap["data_json"], snap["checksum"]),
                    row["selection_id"],
                    data,
                    row["input_checksum"],
                )
                if (
                    job["state"] != "SUCCEEDED"
                    or job["cancel_requested"]
                    or checkpoint.get("snapshot_checksum") != snap["checksum"]
                    or any(
                        type(checkpoint.get(k)) is not int or checkpoint[k] != len(value["items"])
                        for k in ("processed", "total")
                    )
                    or snap["item_count"] != len(value["items"])
                    or snap["ready_at"] != value["ready_at"]
                    or snap["expires_at"] != value["expires_at"]
                ):
                    raise ValueError("member snapshot outcome")
                for item in value["items"]:
                    asset = db.execute(
                        "SELECT sha256 FROM assets WHERE asset_id=?", (item["asset_id"],)
                    ).fetchone()
                    if not asset or asset[0] != item["sha256"]:
                        raise ValueError("member snapshot identity")
            if bound != set(jobs):
                raise ValueError("orphan member selection job")
    except (
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        OverflowError,
        sqlite3.DatabaseError,
        PVIError,
    ) as exc:
        raise PVIError("BACKUP_CORRUPT", "成员选择或任务损坏", 409) from exc
