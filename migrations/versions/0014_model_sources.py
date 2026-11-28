"""Frozen schema0013 -> deterministic source bindings and singleton compatibility.
No imports of model runtimes, no model-file reads, no prediction or publication.
"""

import hashlib
import json
import math
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5

from alembic import op
from sqlalchemy import text

revision = "0014_model_sources"
down_revision = "0013_tag_review"


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def check(ok):
    if not ok:
        raise ValueError("legacy invariant invalid")


def identity(tagger):
    key = {"pixai-tagger-v1.0": "pixai", "SmilingWolf-wd-swinv2-tagger-v3": "wd-swinv2"}.get(tagger)
    key = key or "legacy-" + hashlib.sha256(tagger.encode("utf-8")).hexdigest()
    return (str(uuid5(NAMESPACE_URL, "pvi:model-source:v1:" + key)), key)


def validate_policy(policy, manifest, vocabulary, concepts):
    check(
        isinstance(policy, dict)
        and set(policy) == {"thresholds", "enabled_categories", "mutual_exclusions", "margin"}
    )
    labels = {r["label_id"]: r for r in manifest["label_data"]}
    categories = {r["category"] for r in labels.values()}

    def score(value):
        return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1

    check(
        isinstance(policy["thresholds"], dict)
        and set(policy["thresholds"]) == categories
        and all(score(v) for v in policy["thresholds"].values())
    )
    enabled = policy["enabled_categories"]
    check(
        isinstance(enabled, list)
        and all(isinstance(v, str) for v in enabled)
        and len(enabled) == len(set(enabled))
        and set(enabled) <= categories
        and not set(enabled) & {"artist", "meta", "provenance"}
    )
    check(score(policy["margin"]))
    groups = policy["mutual_exclusions"]
    check(
        isinstance(groups, list)
        and all(
            isinstance(g, list)
            and len(g) >= 2
            and all(isinstance(v, str) for v in g)
            and len(g) == len(set(g))
            and set(g) <= labels.keys()
            for g in groups
        )
    )
    check(
        isinstance(vocabulary, dict)
        and set(vocabulary) == {"format_version", "version", "namespace", "label_manifest_hash", "mappings"}
    )
    check(type(vocabulary["format_version"]) is int and vocabulary["format_version"] == 1)
    check(
        all(
            isinstance(vocabulary[k], str) and 0 < len(vocabulary[k]) <= 128
            for k in ("version", "namespace", "label_manifest_hash")
        )
    )
    mappings = vocabulary["mappings"]
    check(
        isinstance(mappings, dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in mappings.items())
        and mappings.keys() <= labels.keys()
    )
    for lid, cid in mappings.items():
        check(cid in concepts)
        if labels[lid]["category"] in enabled:
            check(concepts[cid]["type"] not in {"artist", "meta"})


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "sqlite" and (not bind.connection.driver_connection.in_transaction):
        bind.exec_driver_sql("BEGIN IMMEDIATE")

    def rows(table):
        return [dict(r) for r in bind.execute(text("SELECT * FROM " + table)).mappings()]

    errors = []
    manifests = {}
    sources = {}
    links = []
    for row in sorted(rows("tagger_manifests"), key=lambda r: (r["created_at"], r["fingerprint"])):
        try:
            m = json.loads(row["manifest_json"])
            check(isinstance(m, dict))
            check(all(isinstance(m.get(k), str) and 1 <= len(m[k]) <= 100 for k in ("tagger_id", "revision")))
            check(type(m.get("output_dimension")) is int and 1 <= m["output_dimension"] <= 100000)
            check(
                isinstance(m.get("label_data"), list)
                and all(
                    isinstance(label, dict)
                    and set(label) == {"label_id", "name", "category"}
                    and all(isinstance(value, str) and 0 < len(value) <= 512 for value in label.values())
                    for label in m["label_data"]
                )
            )
            check(
                len({label["label_id"] for label in m["label_data"]}) == len(m["label_data"])
                and len({label["name"] for label in m["label_data"]}) == len(m["label_data"])
            )
            check(
                digest(m) == row["checksum"]
                and m["tagger_id"] == row["tagger_id"]
                and (m["revision"] == row["revision"])
            )
            check(m["adapter_id"] in {"onnx-tagger-v1", "pixai-local-v1"})
            files = ["weights", "labels"] + (["architecture"] if m["adapter_id"] == "pixai-local-v1" else [])
            check(digest({**m, **{k: {"sha256": m[k]["sha256"]} for k in files}}) == row["fingerprint"])
            check(len(m["label_data"]) == m["output_dimension"])
            sid, key = identity(row["tagger_id"])
            sources.setdefault(
                sid,
                dict(
                    source_id=sid,
                    source_key=key,
                    display_name=row["tagger_id"],
                    model_family_key=row["tagger_id"],
                    state="AVAILABLE",
                    revision=1,
                    created_at=row["created_at"],
                ),
            )
            manifests[row["fingerprint"]] = (m, sid)
        except (ValueError, TypeError, KeyError, AssertionError):
            errors.append("manifest:" + row["fingerprint"])
    vocab = {r["version"]: r for r in rows("tag_vocabularies")}
    profiles = {r["profile_id"]: r for r in rows("tag_prediction_profiles")}
    concepts = {r["concept_id"]: r for r in rows("tag_concepts")}
    for pid, p in sorted(profiles.items()):
        try:
            m, sid = manifests[p["fingerprint"]]
            policy = json.loads(p["policy_json"])
            check(digest(policy) == p["checksum"])
            v = vocab[p["vocabulary_version"]]
            data = json.loads(v["data_json"])
            check(
                digest(data) == v["checksum"]
                and data["label_manifest_hash"] == m["labels"]["sha256"]
                and data["version"] == p["vocabulary_version"]
            )
            validate_policy(policy, m, data, concepts)
            link = dict(
                profile_id=pid, source_id=sid, fingerprint=p["fingerprint"], model_family_key=m["tagger_id"]
            )
            links.append({**link, "checksum": digest(link)})
        except (ValueError, TypeError, KeyError, AssertionError):
            errors.append("profile:" + pid)
    active = rows("tag_active")
    try:
        check(
            len(active) == 1
            and active[0]["singleton"] == 1
            and (type(active[0]["activation_revision"]) is int)
            and (active[0]["activation_revision"] >= 0)
        )
        active = active[0]
        if active["profile_id"] is not None:
            check(active["profile_id"] in profiles and active["projection_id"] is not None)
        if active["projection_id"] is not None:
            pr = (
                bind.execute(
                    text("SELECT * FROM tag_projections WHERE projection_id=:pid"),
                    {"pid": active["projection_id"]},
                )
                .mappings()
                .first()
            )
            check(pr is not None)
            data = json.loads(pr["data_json"])
            check(
                digest(data) == pr["checksum"]
                and data["profile_id"] == pr["profile_id"] == active["profile_id"]
                and type(data["format_version"]) is int
                and data["format_version"] == 1
                and data.get("projection_id") == pr["projection_id"]
                and data.get("taxonomy_revision") == pr["taxonomy_revision"]
                and data.get("prediction_revision") == pr["prediction_revision"]
                and isinstance(data.get("assets"), dict)
                and isinstance(data.get("concepts"), list)
            )
    except (ValueError, TypeError, KeyError, AssertionError, StopIteration):
        errors.append("active-pointer")
    if errors:
        raise RuntimeError("SOURCE_MIGRATION_INVALID: " + ",".join(errors))
    by_profile = {r["profile_id"]: r["source_id"] for r in links}
    hints = {}
    unavailable_hints = []
    for album in rows("albums"):
        try:
            definition = json.loads(album["definition_json"])
            check(isinstance(definition, dict) and digest(definition) == album["checksum"])
            hints[album["album_id"]] = (
                by_profile.get(active["profile_id"])
                if definition.get("label_scope") == "EFFECTIVE"
                and definition.get("query_schema_version") == 2
                else None
            )
        except (ValueError, TypeError, KeyError):
            hints[album["album_id"]] = None
            unavailable_hints.append(album["album_id"])
    journal = {
        "old_schema": down_revision,
        "old_active": active,
        "profile_sources": dict(sorted(by_profile.items())),
        "old_album_source_hints": hints,
        "album_hints_unavailable": sorted(unavailable_hints),
    }
    op.execute(
        "CREATE TABLE tag_model_sources(source_id TEXT PRIMARY KEY,source_key TEXT NOT NULL UNIQUE,display_name TEXT NOT NULL,model_family_key TEXT NOT NULL UNIQUE,state TEXT NOT NULL CHECK(state IN ('AVAILABLE','REVOKED','ARCHIVED')),revision INTEGER NOT NULL,created_at TEXT NOT NULL)"
    )
    op.execute(
        "CREATE TABLE tag_profile_source_links(profile_id TEXT PRIMARY KEY REFERENCES tag_prediction_profiles,source_id TEXT NOT NULL REFERENCES tag_model_sources,fingerprint TEXT NOT NULL,model_family_key TEXT NOT NULL,checksum TEXT NOT NULL)"
    )
    op.execute(
        "CREATE TABLE tag_source_sets(source_set_id TEXT PRIMARY KEY,definition_json TEXT NOT NULL,checksum TEXT NOT NULL,created_at TEXT NOT NULL)"
    )
    op.execute(
        "CREATE TABLE tag_source_active(singleton INTEGER PRIMARY KEY CHECK(singleton=1),source_set_id TEXT REFERENCES tag_source_sets,projection_id TEXT REFERENCES tag_projections,activation_revision INTEGER NOT NULL)"
    )
    op.execute(
        "CREATE TABLE tag_source_migrations(migration_id TEXT PRIMARY KEY,data_json TEXT NOT NULL,checksum TEXT NOT NULL,created_at TEXT NOT NULL)"
    )

    def insert(table, row):
        bind.execute(
            text(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join((':' + k for k in row))})"), row
        )

    for row in sources.values():
        insert("tag_model_sources", row)
    for row in links:
        insert("tag_profile_source_links", row)
    set_id = None
    if active["profile_id"] is not None:
        pid = active["profile_id"]
        definition = {
            "format_version": 1,
            "aggregation_version": 1,
            "members": [{"source_id": by_profile[pid], "profile_id": pid}],
            "conflict_groups": [],
        }
        set_id = digest(definition)
        insert(
            "tag_source_sets",
            dict(
                source_set_id=set_id,
                definition_json=canonical(definition),
                checksum=set_id,
                created_at=profiles[pid]["created_at"],
            ),
        )
    insert(
        "tag_source_active",
        dict(
            singleton=1,
            source_set_id=set_id,
            projection_id=active["projection_id"],
            activation_revision=active["activation_revision"],
        ),
    )
    insert(
        "tag_source_migrations",
        dict(
            migration_id=revision,
            data_json=canonical(journal),
            checksum=digest(journal),
            created_at=datetime.now(timezone.utc).isoformat(),
        ),
    )


def downgrade():
    raise RuntimeError("Restore a verified backup")
