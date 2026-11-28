"""Measure source-set publication on an isolated, densely labeled synthetic catalog."""

import argparse
import json
from collections import Counter
from pathlib import Path
from time import perf_counter, time

from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError

from pvi_core.bootstrap.container import build, maintenance, maintenance_store
from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.kernel.types import now, uid
from pvi_core.platform.config import load_settings
from pvi_core.vision.adapters.prediction_pack import PACK_ROOT, build_pack_records
from pvi_core.workflows.catalog_query import CatalogQuery
from pvi_core.workflows.catalog_query_types import CatalogRequest
from pvi_core.workflows.source_sets import KIND
from scripts.capacity_baseline_replay import ensure_current_schema
from scripts.capacity_catalog_bench import fixture
from scripts.capacity_tag_formal_replay import compare_formal
from scripts.synthetic_tagger import register_synthetic_tagger
from services.desktop.runtime_controller import write_profile
from services.worker.main import run_worker


def measure_publication(c):
    statements = Counter()
    write_transactions = []
    writing = {}
    publishing = set()
    publication_write = []

    def observe(conn, _cursor, statement, _parameters, _context, _multiple):
        sql = statement.lower()
        statements["total"] += 1
        if "tag_raw_observations" in sql:
            statements["observation_" + sql.split()[0]] += 1
        if sql == "begin immediate":
            writing[conn] = perf_counter()
        if sql.startswith("insert into tag_projections "):
            publishing.add(conn)

    def commit(conn):
        started = writing.pop(conn, None)
        if started is not None:
            elapsed = perf_counter() - started
            write_transactions.append(elapsed)
            if conn in publishing:
                publication_write.append(elapsed)
        publishing.discard(conn)

    def rollback(conn):
        writing.pop(conn, None)
        publishing.discard(conn)

    started = perf_counter()
    event.listen(c.store.engine, "before_cursor_execute", observe)
    event.listen(c.store.engine, "commit", commit)
    event.listen(c.store.engine, "rollback", rollback)
    try:
        run_worker(c, once=True)
    finally:
        event.remove(c.store.engine, "before_cursor_execute", observe)
        event.remove(c.store.engine, "commit", commit)
        event.remove(c.store.engine, "rollback", rollback)
    return {
        "publish_seconds": perf_counter() - started,
        "statements": dict(statements),
        "write_transaction_seconds_before_commit": write_transactions,
        "activation_write_seconds_before_commit": publication_write,
    }


def published_count(c, tx, pointer):
    row = c.source_sets.pub.projection_record(tx, pointer["projection_id"])
    generation = json.loads(row["data_json"])
    return sum(
        len(source["predicted"])
        for chunk_id in generation["chunks"]
        for item in c.source_sets.pub.chunk(tx, chunk_id)["rows"]
        for source in item["sources"].values()
    )


def seed_pack(c, assets, fingerprint, manifest, profile, scores):
    label_hash = manifest["labels"]["sha256"]
    root = f"{PACK_ROOT}/{uid().replace('-', '')}"

    def document(asset):
        return {
            "format_version": 1,
            "asset_sha256": asset["sha256"],
            "fingerprint": fingerprint,
            "label_manifest_hash": label_hash,
            "scores": scores,
        }

    def records():
        for asset in assets:
            output = document(asset)
            yield checksum(output), canonical(output).encode()

    stats = build_pack_records(c.settings.data_dir / root, records(), 16 * 1024**2)
    prediction = text(
        "INSERT INTO tag_prediction_artifacts(prediction_id,asset_id,asset_sha256,fingerprint,"
        "output_ref,checksum,label_manifest_hash,created_at) "
        "VALUES(:id,:asset,:sha,:fingerprint,:ref,:digest,:labels,:created)"
    )
    assignment = text(
        "INSERT INTO tag_prediction_assignments(profile_id,asset_id,prediction_id,state,revision) "
        "VALUES(:profile,:asset,:id,'READY',1)"
    )
    created = now()
    for start in range(0, len(assets), 4096):
        rows = []
        for asset in assets[start : start + 4096]:
            digest = checksum(document(asset))
            rows.append(
                dict(
                    id=uid(),
                    asset=asset["asset_id"],
                    sha=asset["sha256"],
                    fingerprint=fingerprint,
                    ref=f"{root}/{digest}.json",
                    digest=digest,
                    labels=label_hash,
                    created=created,
                    profile=profile["profile_id"],
                )
            )
        with c.store.write() as tx:
            tx.connection.execute(prediction, rows)
            tx.connection.execute(assignment, rows)
    return stats


def run(target, count, labels, scoped=False, packed=False, seed_only=False):
    settings, profile_path = fixture(target, count, 48881)
    settings.modules.taxonomy = True
    settings.modules.vision_tagger = True
    write_profile(settings, profile_path)
    c = build(settings)
    try:
        registered, _, _ = register_synthetic_tagger(c, target, label_count=labels)
        fp = registered["fingerprint"]
        with c.store.write() as tx:
            manifest = c.taggers.manifest(tx, fp)
            profile = c.tags.create_profile(
                tx,
                dict(
                    tagger_fingerprint=fp,
                    vocabulary_pack_version="synthetic-v1",
                    policy=dict(
                        thresholds={"general": 0.5},
                        enabled_categories=["general"],
                        mutual_exclusions=[],
                        margin=0,
                    ),
                ),
                manifest,
            )
            assets = c.assets.tag_snapshot(tx)
        assert len(assets) == count + 1
        started = perf_counter()
        # Include the hidden sentinel in publication, as the production catalog does.
        scores = [0.9] * labels
        pack = seed_pack(c, assets, fp, manifest, profile, scores) if packed else None
        if not packed:
            for start in range(0, len(assets), 64):
                outputs = [
                    c.taggers.prepare_output(asset, fp, manifest, scores)
                    for asset in assets[start : start + 64]
                ]
                with c.store.write() as tx:
                    for output in outputs:
                        prediction = c.taggers.save(tx, output)
                        c.tags.assignment(
                            tx,
                            profile["profile_id"],
                            prediction["asset_id"],
                            "READY",
                            prediction_id=prediction["prediction_id"],
                        )
        source = {"source_id": profile["model_source_id"], "profile_id": profile["profile_id"]}
        with c.store.write() as tx:
            c.store.bump(tx, "prediction")
            sid = c.source_sets.create(
                tx,
                {"format_version": 1, "aggregation_version": 1, "members": [source], "conflict_groups": []},
            )["source_set_id"]
            if not scoped and not seed_only:
                frozen = c.source_sets.freeze(tx, sid, activate=True)
                build_job = c.source_sets.queue(tx, frozen)
        if seed_only:
            return {"state": "SEEDED", "visible_assets": count, "publication_assets": len(assets),
                    "labels_per_asset": labels, "expected_postings": len(assets) * labels,
                    "pack": pack, "setup_seconds": perf_counter() - started}
        if scoped:
            selection = c.source_sets.preview(sid, {"library_scope": {"mode": "ALL_ENABLED", "ids": []}})
            prepared = c.source_sets.prepare_activation(
                sid,
                {
                    "selection_id": selection["selection_id"],
                    "expected_activation_revision": 0,
                    "expected_projection_id": None,
                },
            )
            with c.store.write() as tx:
                build_job = c.source_sets.accept_activation(tx, prepared)
        setup_seconds = perf_counter() - started
        timings = measure_publication(c)
        with c.store.read() as tx:
            completed = c.jobs.get(tx, build_job["job_id"])
            pointer = c.tags.sources.pointer(tx)
            stored = tx.connection.execute(text("SELECT count(*) FROM tag_raw_observations")).scalar_one()
            if completed["state"] == "SUCCEEDED":
                published = published_count(c, tx, pointer)
                assert published == stored == len(assets) * labels
            else:
                published = 0
                assert pointer["projection_id"] is None
        return {
            "visible_assets": count,
            "publication_assets": len(assets),
            "labels_per_asset": labels,
            "scoped_activation": scoped,
            "pack": pack,
            "expected_postings": len(assets) * labels,
            "stored_observations": stored,
            "published_postings": published,
            "state": completed["state"],
            "error": completed.get("error"),
            "setup_seconds": setup_seconds,
            **timings,
        }
    finally:
        c.store.engine.dispose()


def resume(seed, target):
    control = json.loads((seed / "result.json").read_bytes())
    target.mkdir()
    settings = load_settings(seed / "local.toml")
    service = maintenance()
    store = maintenance_store(settings)
    started = perf_counter()
    try:
        backup = service.backup(store, settings.data_dir, target / "before-retry")
    finally:
        store.engine.dispose()
    backup_seconds = perf_counter() - started
    settings = settings.model_copy(update={"data_dir": target / "data"})
    started = perf_counter()
    service.restore(target / "before-retry", settings.data_dir)
    restore_seconds = perf_counter() - started
    profile = write_profile(settings, target / "local.toml")
    ensure_current_schema(profile)
    c = build(settings)
    try:
        with c.store.write() as tx:
            jid = tx.connection.execute(
                text("SELECT job_id FROM jobs WHERE kind=:kind AND state='FAILED'"),
                {"kind": KIND},
            ).scalar_one()
            previous = c.jobs.get(tx, jid)
            bid = previous["payload"]["build_id"]
            prefix = json.loads(c.source_sets.pub.build(tx, bid)["chunks_json"])
            assert prefix and c.tags.sources.pointer(tx)["projection_id"] is None
            retry = c.source_sets.retry(tx, previous)
        timings = measure_publication(c)
        with c.store.read() as tx:
            completed = c.jobs.get(tx, retry["job_id"])
            chunks = json.loads(c.source_sets.pub.build(tx, bid)["chunks_json"])
            assert chunks[: len(prefix)] == prefix
            stored = tx.connection.execute(text("SELECT count(*) FROM tag_raw_observations")).scalar_one()
            pointer = c.tags.sources.pointer(tx)
            published = published_count(c, tx, pointer) if pointer["projection_id"] else 0
        if completed["state"] == "SUCCEEDED":
            assert published == stored == control["expected_postings"]
        return {
            "expected_postings": control["expected_postings"],
            "stored_observations": stored,
            "published_postings": published,
            "reused_chunks": len(prefix),
            "total_chunks": len(chunks),
            "state": completed["state"],
            "error": completed.get("error"),
            "backup_seconds": backup_seconds,
            "restore_seconds": restore_seconds,
            "backup_files": backup["file_count"],
            **timings,
        }
    finally:
        c.store.engine.dispose()


def continue_seeded(target, count, labels):
    settings = load_settings(target / "local.toml")
    c = build(settings)
    try:
        with c.store.read() as tx:
            (source_id,) = tx.connection.execute(text("SELECT source_set_id FROM tag_source_sets")).one()
            seeded = tx.connection.execute(text("SELECT count(*) FROM tag_prediction_artifacts")).scalar_one()
            assert seeded == count + 1 and not c.tags.sources.pointer(tx)["projection_id"]
            assert not tx.connection.execute(text("SELECT 1 FROM jobs LIMIT 1")).first()
        started = perf_counter()
        selection = c.source_sets.preview(source_id, {"library_scope": {"mode": "ALL_ENABLED", "ids": []}})
        plan = c.source_sets.prepare_activation(source_id, {
            "selection_id": selection["selection_id"], "expected_activation_revision": 0,
            "expected_projection_id": None,
        })
        with c.store.write() as tx:
            queued = c.source_sets.accept_activation(tx, plan)
        setup_seconds = perf_counter() - started
        metrics = measure_publication(c)
        with c.store.read() as tx:
            job = c.jobs.get(tx, queued["job_id"])
            pointer = c.tags.sources.pointer(tx)
            actual = published_count(c, tx, pointer) if pointer["projection_id"] else 0
            stored = tx.connection.execute(text("SELECT count(*) FROM tag_raw_observations")).scalar_one()
        expected = seeded * labels
        if job["state"] == "SUCCEEDED":
            assert stored == actual == expected
        return {"visible_assets": count, "publication_assets": seeded, "labels_per_asset": labels,
                "expected_postings": expected, "stored_observations": stored, "published_postings": actual,
                "setup_seconds": setup_seconds, "state": job["state"], "error": job.get("error"), **metrics}
    finally:
        c.store.engine.dispose()


def reclaim_publication(target, count, labels):
    settings = load_settings(target / "local.toml")
    c = build(settings)
    try:
        with c.store.read() as tx:
            (jid,) = tx.connection.execute(
                text("SELECT job_id FROM jobs WHERE kind=:kind ORDER BY created_at DESC,job_id DESC LIMIT 1"),
                {"kind": KIND},
            ).one()
            job = c.jobs.get(tx, jid)
            assert (job["state"] in {"QUEUED", "FAILED"}
                    or (job["state"] == "RUNNING" and job["lease_until"] < time()))
            bid = job["payload"]["build_id"]
            prefix = json.loads(c.source_sets.pub.build(tx, bid)["chunks_json"])
            assert prefix and not c.tags.sources.pointer(tx)["projection_id"]
        if job["state"] == "FAILED":
            with c.store.write() as tx:
                jid = c.source_sets.retry(tx, job)["job_id"]
        metrics = measure_publication(c)
        with c.store.read() as tx:
            result = c.jobs.get(tx, jid)
            chunks = json.loads(c.source_sets.pub.build(tx, bid)["chunks_json"])
            assert chunks[:len(prefix)] == prefix
            pointer = c.tags.sources.pointer(tx)
            published = published_count(c, tx, pointer) if pointer["projection_id"] else 0
            read_error = None
            try:
                stored = tx.connection.execute(text("SELECT count(*) FROM tag_raw_observations")).scalar_one()
            except DBAPIError as exc:
                if result["state"] == "SUCCEEDED":
                    raise
                stored = None
                read_error = getattr(exc.orig, "sqlite_errorname", type(exc.orig).__name__)
        expected = (count + 1) * labels
        if result["state"] == "SUCCEEDED":
            assert published == stored == expected
        return {"visible_assets": count, "labels_per_asset": labels, "expected_postings": expected,
                "reused_chunks": len(prefix), "total_chunks": len(chunks), "stored_observations": stored,
                "published_postings": published, "state": result["state"], "error": result.get("error"),
                "observation_read_error": read_error, **metrics}
    finally:
        c.store.engine.dispose()


def repeat_publication(target):
    settings = load_settings(target / "local.toml")
    prior_result = target / "result.json"
    expected = json.loads(prior_result.read_bytes()).get("expected_postings") if prior_result.is_file() else None
    c = build(settings)
    try:
        clock = perf_counter()
        with c.store.read() as tx:
            original = c.tags.sources.pointer(tx)
            if not original["projection_id"]:
                raise ValueError("Expected an existing published source generation")
        proposed = c.source_sets.prepare_rebuild()
        with c.store.write() as tx:
            build_job = c.source_sets.accept_activation(tx, proposed)
        prepared = perf_counter() - clock
        timings = measure_publication(c)
        with c.store.read() as tx:
            completed = c.jobs.get(tx, build_job["job_id"])
            pointer = c.tags.sources.pointer(tx)
            counts = {}
            if completed["state"] == "SUCCEEDED":
                assert pointer["projection_id"] != original["projection_id"]
                assert pointer["source_set_id"] == original["source_set_id"]
                assert pointer["activation_revision"] == original["activation_revision"]
                if expected is not None:
                    stored = tx.connection.execute(text("SELECT count(*) FROM tag_raw_observations")).scalar_one()
                    published = published_count(c, tx, pointer)
                    assert stored == published == expected
                    counts = {"stored_observations": stored, "published_postings": published}
            return {
                "state": completed["state"], "error": completed.get("error"), "prepare_seconds": prepared,
                **timings, **counts,
            }
    finally:
        c.store.engine.dispose()


def run_queries(target, reader, rounds):
    settings = load_settings(target / "local.toml")
    c = build(settings)
    try:
        if reader == "legacy":
            c.source_sets.pub.paged_reader = lambda tx, row: None
        else:
            with c.store.read() as tx:
                row = c.source_sets.pub.projection_record(tx, c.tags.sources.pointer(tx)["projection_id"])
                assert "chunk_ends" in json.loads(row["data_json"])
        query = CatalogQuery(c.store, c.assets, c.tag_projection)
        request = CatalogRequest.model_validate(
            {
                "filter_query": "raw_tag:test_shape OR NOT raw_tag:blue_sky",
                "prediction_scope": {"selection": "ALL_ACTIVE", "source_ids": [], "support": "ANY"},
                "limit": 42,
                "page_offset": 84,
            }
        ).model_dump(mode="json")
        samples = []
        digest = None
        for _ in range(rounds):
            started = perf_counter()
            with c.store.read() as tx:
                result = query.execute(tx, request)
            samples.append(perf_counter() - started)
            exact = checksum(result)
            assert digest is None or digest == exact
            digest = exact
        return {
            "reader": reader,
            "result_sha256": digest,
            "ordered_asset_sha256": checksum([row["asset_id"] for row in result["items"]]),
            "hits": result["count"],
            "unknown": result["query_unknown_count"],
            "seconds": samples,
        }
    finally:
        c.store.engine.dispose()


def formal_dense(target, evidence, restore_target):
    expected = json.loads((target / "result.json").read_bytes())["visible_assets"]
    query = {"filter_query": 'raw_tag:"test_shape"', "query_schema_version": 3, "limit": 42,
             "page_offset": 84, "label_scope": "EFFECTIVE",
             "prediction_scope": {"selection": "ALL_ACTIVE", "source_ids": [], "support": "ANY"}}
    terms = [{"field": "raw_tag", "value": "test_shape", "group": "include"}]
    before = compare_formal(target, evidence, {}, requested=query, terms=terms, expected=(expected, 0), home_source="any")
    if restore_target is None:
        return
    settings = load_settings(target / "local.toml")
    store = maintenance_store(settings)
    service = maintenance()
    started = perf_counter()
    try:
        backup = service.backup(store, settings.data_dir, restore_target / "backup")
    finally:
        store.engine.dispose()
    backed_up = perf_counter()
    restored = settings.model_copy(update={"data_dir": restore_target / "data"})
    service.restore(restore_target / "backup", restored.data_dir)
    restored_at = perf_counter()
    profile = restore_target / "local.toml"
    write_profile(restored, profile)
    ensure_current_schema(profile)
    recovery = {
        "backup_files": backup["file_count"], "backup_seconds": backed_up - started,
        "restore_seconds": restored_at - backed_up,
        "schema_check_and_migration_seconds": perf_counter() - restored_at,
    }
    (restore_target / "recovery.json").write_text(json.dumps(recovery, indent=2) + "\n", encoding="utf8")
    recovered = compare_formal(restore_target, restore_target / "formal.json", recovery,
                               requested=query, terms=terms, expected=(expected, 0), home_source="any")
    assert recovered["ordered_asset_sha256"] == before["ordered_asset_sha256"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    parser.add_argument("--assets", type=int, default=1024)
    parser.add_argument("--labels", type=int, default=128)
    parser.add_argument("--query", choices=["legacy", "paged", "indexed"])
    parser.add_argument("--query-evidence", type=Path)
    parser.add_argument("--formal-to", type=Path, help="Compare Home, CLI and MCP on an existing dense fixture")
    parser.add_argument("--formal-restore-to", type=Path, help="Also restore into an independent directory")
    parser.add_argument("--continue-to", type=Path, help="Continue a seeded fixture whose initial preview did not finish")
    parser.add_argument("--reclaim-to", type=Path, help="Reclaim an expired lease or retry a failed isolated job")
    parser.add_argument("--republish-to", type=Path, help="Republish an existing isolated fixture and save new timings")
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--scoped-activation", action="store_true")
    parser.add_argument("--seed-only", action="store_true", help="Stage validated predictions without queuing a publication")
    parser.add_argument(
        "--pack-seed", action="store_true", help="Store synthetic predictions as verified packed frames"
    )
    parser.add_argument(
        "--resume-from", type=Path, help="Failed offline fixture to back up, restore and retry"
    )
    args = parser.parse_args()
    if args.assets < 42 or not 2 <= args.labels <= 50_000:
        parser.error("Use at least 42 assets and 2–50,000 labels")
    target = args.target.resolve()
    if args.formal_to:
        formal_dense(target, args.formal_to.resolve(), args.formal_restore_to.resolve() if args.formal_restore_to else None)
        raise SystemExit(0)
    if args.query:
        if args.rounds < 1:
            parser.error("Use at least one round")
        result = run_queries(target, args.query, args.rounds)
        evidence = args.query_evidence or target / f"query-{args.query}.json"
        with evidence.open("x", encoding="utf8") as output:
            json.dump(result, output, indent=2)
            output.write("\n")
        print(json.dumps(result))
        raise SystemExit(0)
    if args.republish_to:
        with args.republish_to.open("x", encoding="utf8") as evidence:
            result = repeat_publication(target)
            json.dump(result, evidence, indent=2)
        raise SystemExit(0 if result["state"] == "SUCCEEDED" else 1)
    if args.continue_to:
        with args.continue_to.open("x", encoding="utf8") as evidence:
            result = continue_seeded(target, args.assets, args.labels)
            json.dump(result, evidence, indent=2)
        raise SystemExit(0 if result["state"] == "SUCCEEDED" else 1)
    if args.reclaim_to:
        with args.reclaim_to.open("x", encoding="utf8") as evidence:
            result = reclaim_publication(target, args.assets, args.labels)
            json.dump(result, evidence, indent=2)
        raise SystemExit(0 if result["state"] == "SUCCEEDED" else 1)
    result = (
        resume(args.resume_from.resolve(), target)
        if args.resume_from
        else run(target, args.assets, args.labels, args.scoped_activation, args.pack_seed, args.seed_only)
    )
    (target / "result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf8")
    print(
        json.dumps(
            {key: value for key, value in result.items() if key != "write_transaction_seconds_before_commit"}
        )
    )
    raise SystemExit(0 if result["state"] in {"SUCCEEDED", "SEEDED"} else 1)
