import json
import tracemalloc
from contextlib import contextmanager
from types import SimpleNamespace

from sqlalchemy import create_engine

from pvi_core.evaluation.annotation import digest as protection_digest
from pvi_core.evaluation.protected_assets import ProtectedAssets
from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.workflows.collection_task_plan import ACTIVE_RUNS, PAIRS, preview


def test_page_lookups_are_indexed(container):
    with container.store.read() as tx:
        def explain(sql, params):
            rows = tx.connection.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)
            return "\n".join(row[3] for row in rows)

        active = explain(ACTIVE_RUNS, ("profile",))
        assert "jobs_queue" in active and "prediction_runs_job_profile" in active, active
        artifacts = explain(PAIRS, ('["asset"]', "fingerprint", "profile", 33))
        assert "prediction_artifacts_asset" in artifacts, artifacts
        assert "SCAN tag_prediction_artifacts" not in artifacts, artifacts


def test_isolated_plan(tmp_path):
    engine = create_engine("sqlite:///" + (tmp_path / "catalog.db").as_posix())
    schema = """
    CREATE TABLE libraries(library_id,enabled,revision,retired_at);
    CREATE TABLE assets(asset_id PRIMARY KEY,sha256,retired_at);
    CREATE TABLE asset_files(library_id,asset_id,status);
    CREATE INDEX asset_files_asset ON asset_files(asset_id,status);
    CREATE TABLE asset_visibility(asset_id PRIMARY KEY,hidden);
    CREATE TABLE people_scans(asset_id PRIMARY KEY,job_id);
    CREATE TABLE tag_source_active(singleton,projection_id);
    CREATE TABLE tag_projections(projection_id,prediction_revision);
    CREATE TABLE revisions(name,value);
    CREATE TABLE retrieval_batches(batch_id,manifest_json,checksum);
    CREATE TABLE annotation_projects(project_id,source_json,pool_hash,purpose);
    CREATE TABLE annotation_project_assets(project_id,asset_id,asset_sha256,ordinal);
    CREATE TABLE jobs(job_id,state);
    CREATE TABLE tag_prediction_runs(job_id,profile_id,manifest_json,checksum);
    CREATE TABLE app_state(name,value);
    CREATE TABLE tag_prediction_assignments(asset_id,profile_id,state,prediction_id);
    CREATE TABLE tag_prediction_artifacts(asset_id,fingerprint,prediction_id,asset_sha256,checksum,
        execution_recipe_id,output_ref,label_manifest_hash);
    """
    members = [dict(source_id=s, profile_id=s, fingerprint=checksum(s)) for s in ("WD", "Pix")]
    context = dict(members=members, source_set_id="sources", activation_revision=1)
    manifest = dict(
        labels={"sha256": checksum("labels")},
        label_data=["fixture"],
        output_dimension=1,
        preprocess=dict(size=32, layout="NCHW"),
    )
    with engine.begin() as db:
        for stmt in schema.split(";"):
            if stmt.strip():
                db.exec_driver_sql(stmt)
        db.exec_driver_sql("INSERT INTO libraries VALUES('lib',1,1,NULL)")
        db.exec_driver_sql("INSERT INTO revisions VALUES('catalog',1),('prediction',2)")
        db.exec_driver_sql("INSERT INTO tag_source_active VALUES(1,'proj')")
        db.exec_driver_sql("INSERT INTO tag_projections VALUES('proj',1)")
        pending = {"context": {"source_set_id": "sources", "activation_revision": 1}}
        db.exec_driver_sql(
            "INSERT INTO app_state VALUES('automatic-tag-publication',?)", (json.dumps(pending),)
        )
        db.exec_driver_sql("INSERT INTO app_state VALUES('automatic-tag-publication:a','2')")
        db.exec_driver_sql("INSERT INTO people_scans VALUES('a','old')")
        pool = {"assets": [{"sha256": checksum("g")}]}
        db.exec_driver_sql(
            "INSERT INTO retrieval_batches VALUES('batch',?,?)", (canonical(pool), protection_digest(pool))
        )
        run = {"assets": [{"asset_id": "i"}]}
        db.exec_driver_sql("INSERT INTO jobs VALUES('work','RUNNING')")
        db.exec_driver_sql(
            "INSERT INTO tag_prediction_runs VALUES('work','WD',?,?)", (canonical(run), checksum(run))
        )
        (tmp_path / "tag-predictions").mkdir()
        for aid in "abcdefghi":
            db.exec_driver_sql("INSERT INTO assets VALUES(?,?,NULL)", (aid, checksum(aid)))
            db.exec_driver_sql("INSERT INTO asset_visibility VALUES(?,?)", (aid, int(aid == "f")))
            db.exec_driver_sql(
                "INSERT INTO asset_files VALUES('lib',?,?)", (aid, "MISSING" if aid == "h" else "AVAILABLE")
            )
        db.exec_driver_sql("INSERT INTO asset_files VALUES('lib','a','AVAILABLE')")
        for aid, sid in [("a", "WD"), ("a", "Pix"), ("b", "WD"), ("c", "WD"), ("d", "WD"), ("e", "WD")]:
            fp = checksum(sid)
            evidence = dict(
                asset_sha256=checksum(aid),
                model_fingerprint=fp,
                preprocess_fingerprint=fp,
                dtype="<f4",
                layout="NCHW",
                shape=[1, 3, 32, 32],
            )
            evidence.update(cache_key=checksum(evidence), format_version=1, input_sha256=checksum("input"))
            payload = dict(
                asset_sha256=checksum(aid),
                fingerprint=fp,
                label_manifest_hash=checksum("labels"),
                scores=[0.5],
                input_provenance=evidence,
                format_version=3,
                execution_recipe_id=sid,
            )
            digest = checksum(payload)
            ref = f"tag-predictions/{digest}.json"
            (tmp_path / ref).write_bytes(b"bad" if aid == "d" else canonical(payload).encode())
            if aid == "c":
                from pvi_core.vision.adapters.prediction_pack import build_pack_records

                folder = tmp_path / "tag-predictions" / "pack-v1" / ("a" * 32)
                build_pack_records(folder, [(digest, canonical(payload).encode())], 65536)
                ref = (folder / (digest + ".json")).relative_to(tmp_path).as_posix()
            db.exec_driver_sql(
                "INSERT INTO tag_prediction_artifacts VALUES(?,?,?,?,?,?,?,?)",
                (
                    aid,
                    fp,
                    aid + sid,
                    checksum(aid),
                    digest,
                    None if aid == "e" else sid,
                    ref,
                    checksum("labels"),
                ),
            )
            if aid != "c":
                db.exec_driver_sql(
                    "INSERT INTO tag_prediction_assignments VALUES(?,?,'READY',?)", (aid, sid, aid + sid)
                )

    @contextmanager
    def read():
        with engine.connect() as db:
            db.exec_driver_sql("PRAGMA query_only=ON")
            db.exec_driver_sql("BEGIN")
            yield SimpleNamespace(connection=db)

    vision = SimpleNamespace(manifest=lambda tx, fp: manifest, execution_recipe=lambda tx, r, fp: {r: fp})
    c = SimpleNamespace(
        store=SimpleNamespace(read=read),
        settings=SimpleNamespace(data_dir=tmp_path),
        ingest_tagging=SimpleNamespace(
            context=lambda tx: context.copy(), vision=vision, protection=ProtectedAssets()
        ),
    )
    options = dict(recipes={"WD": "WD", "Pix": "Pix"}, time_ms=500, limit=64)
    with engine.connect() as db:
        before = list(db.connection.driver_connection.iterdump())
    tracemalloc.start()
    result = preview(c, "lib", **options)
    assert result.get("reason") is None, result
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    truth = {
        "a": ("READY", "READY"),
        "b": ("READY", "MISSING"),
        "c": ("REUSABLE", "MISSING"),
        "d": ("UNKNOWN", "MISSING"),
        "e": ("UNKNOWN", "MISSING"),
        "f": ("EXCLUDED", "EXCLUDED"),
        "g": ("EXCLUDED", "EXCLUDED"),
        "h": ("EXCLUDED", "EXCLUDED"),
        "i": ("IN_FLIGHT", "MISSING"),
    }
    assert {(r["asset_id"], r["source_id"]): r["state"] for r in result["pairs"]} == {
        (aid, sid): states[i] for aid, states in truth.items() for i, sid in enumerate(("WD", "Pix"))
    }
    assert (result["path_count"], result["asset_count"], result["pair_count"]) == (10, 9, 18)
    assert result["faces"]["a"] == "HISTORICAL_RECEIPT" and result["faces"]["b"] == "NO_RECEIPT"
    assert result["publication"] == "WATERMARK_BEHIND"
    first = preview(c, "lib", **(options | {"limit": 1}))
    assert first["counts"] == {"READY": 2} and first["publication_due_assets"] == ["a"]
    assert preview(c, "lib", **(options | {"limit": 1, "artifacts": 0}))["counts"] == {"UNKNOWN": 2}
    limited = preview(c, "lib", **(options | {"limit": 1, "byte_limit": 1}))
    assert limited["usage"]["bytes"] == 0 and limited["pairs"][0]["reason"] == "BYTE_BUDGET"
    second = preview(
        c, "lib", after=first["next_after"], expected=first["snapshot"], **(options | {"limit": 1})
    )
    assert second["counts"] == {"READY": 1, "MISSING": 1}
    assert preview(c, "lib", sources=["Pix"], **options)["pair_count"] == 9

    def pair(plan, aid, sid):
        return next(r for r in plan["pairs"] if r["asset_id"] == aid and r["source_id"] == sid)

    assert pair(result, "c", "WD")["next_step"] == "VERIFY_AND_LINK"
    assert pair(result, "d", "WD")["next_step"] == "REPAIR_ARTIFACT"
    assert pair(preview(c, "lib", limit=9), "c", "WD")["next_step"] == "RESOLVE_RECIPE"
    assert pair(preview(c, "lib", **(options | {"byte_limit": 0})), "c", "WD")["state"] == "UNKNOWN"
    assert (
        pair(preview(c, "lib", **(options | {"recipes": {"WD": "target"}})), "c", "WD")["reason"]
        == "NO_EXACT_RECIPE"
    )
    context["activation_revision"] = 2
    assert preview(c, "lib", expected=result["snapshot"], **options)["reason"] == "SNAPSHOT_CHANGED"
    context["activation_revision"] = 1
    with engine.connect() as db:
        assert before == list(db.connection.driver_connection.iterdump())
        db.exec_driver_sql("PRAGMA query_only=OFF")
        db.exec_driver_sql("UPDATE revisions SET value=2 WHERE name='catalog'")
        db.commit()
    assert preview(c, "lib", expected=result["snapshot"], **options)["reason"] == "SNAPSHOT_CHANGED"
    print(json.dumps(dict(**result["usage"], peak_python_bytes=peak, unknown=result["unknown_fraction"])))
    with engine.begin() as db:
        db.exec_driver_sql("PRAGMA query_only=OFF")
        keys = [f"scale{i:04}" for i in range(1024)]
        db.exec_driver_sql("INSERT INTO assets VALUES(?,?,NULL)", [(k, checksum(k)) for k in keys])
        db.exec_driver_sql("INSERT INTO asset_files VALUES('lib',?,'AVAILABLE')", [(k,) for k in keys])
        db.exec_driver_sql("INSERT INTO asset_visibility VALUES(?,0)", [(k,) for k in keys])
    large = preview(c, "lib", **options)
    assert len(large["pairs"]) == 128 and large["usage"]["queries"] == result["usage"]["queries"]
    print("1024 additional assets:", large["usage"])
    shard = next((tmp_path / "tag-predictions" / "pack-v1").rglob("*.zst"))
    original = shard.read_bytes()
    shard.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    damaged = preview(c, "lib", **options)
    assert pair(damaged, "c", "WD")["next_step"] == "REPAIR_ARTIFACT"
    assert pair(damaged, "b", "Pix")["next_step"] == "EXECUTION_PREFLIGHT"
    with engine.begin() as db:
        db.exec_driver_sql("PRAGMA query_only=OFF")
        db.exec_driver_sql(
            "INSERT INTO retrieval_batches VALUES('oversize',?,?)", (" " * 131073, "unverified")
        )
    blocked = preview(c, "lib", **options)
    assert pair(blocked, "b", "Pix")["next_step"] == "BLOCK" and blocked["usage"]["bytes"] == 0
    engine.dispose()


def test_migrated_catalog_context(container):
    """Real store, pointer, profile and protection reader; no application startup or worker."""
    from pvi_core.kernel.model_sources import singleton_definition, source_identity

    c = container
    c.tags.enabled = True
    manifest = dict(
        tagger_id="fixture",
        revision="1",
        adapter_id="onnx-tagger-v1",
        weights={"sha256": checksum("weights")},
        labels={"sha256": checksum("labels")},
        preprocess={"size": 32, "layout": "NCHW"},
        label_data=["fixture"],
        output_dimension=1,
        output_type="probabilities",
    )
    fp = checksum(manifest)
    sid, key = source_identity("fixture")
    definition = singleton_definition(sid, "profile")
    source_set = checksum(definition)
    binding = dict(profile_id="profile", source_id=sid, fingerprint=fp, model_family_key="fixture")
    with c.store.write() as tx:
        run = tx.connection.exec_driver_sql
        run(
            "INSERT INTO libraries(library_id,root,root_key,display_name,created_at) VALUES('L','x','x','L','t')"
        )
        run("INSERT INTO tagger_manifests VALUES(?,'fixture','1',?,?,'t')", (fp, canonical(manifest), fp))
        run("INSERT INTO tag_vocabularies VALUES('v','{}',?,'t')", (checksum({}),))
        run("INSERT INTO tag_prediction_profiles VALUES('profile',?,'v','{}',?,'t')", (fp, checksum({})))
        run("INSERT INTO tag_model_sources VALUES(?,?,'fixture','fixture','AVAILABLE',1,'t')", (sid, key))
        run(
            "INSERT INTO tag_profile_source_links VALUES('profile',?,?,'fixture',?)",
            (sid, fp, checksum(binding)),
        )
        run("INSERT INTO tag_source_sets VALUES(?,?,?,'t')", (source_set, canonical(definition), source_set))
        run(
            "INSERT INTO tag_projections(projection_id,profile_id,taxonomy_revision,prediction_revision,data_json,"
            "checksum,created_at,format_version,source_set_id) VALUES('proj','profile',0,0,'{}',?,'t',3,?)",
            (checksum({}), source_set),
        )
        run(
            "UPDATE tag_source_active SET projection_id='proj',source_set_id=?,activation_revision=1",
            (source_set,),
        )
        run("UPDATE tag_active SET profile_id='profile',projection_id='proj',activation_revision=1")
        run(
            "INSERT INTO assets(asset_id,sha256,format,width,height,created_at) VALUES('sample',?,'PNG',1,1,'t')",
            (checksum("sample"),),
        )
        run(
            "INSERT INTO asset_files(file_id,library_id,normalized_path,asset_id,status) "
            "VALUES('file','L','does-not-exist','sample','AVAILABLE')"
        )
        run("INSERT INTO asset_visibility(asset_id,hidden) VALUES('sample',0)")
    with c.store.read() as tx:
        before = list(tx.connection.connection.driver_connection.iterdump())
    result = preview(c, "L", time_ms=500)
    assert result.get("reason") is None, result
    assert result["snapshot"]["sources"] == [sid] and result["counts"] == {"MISSING": 1}
    with c.store.read() as tx:
        assert before == list(tx.connection.connection.driver_connection.iterdump())
    print("migrated catalog:", result["usage"])

    # Hand-authored projection truth: sample has a successful observation with zero
    # surviving labels. The other registered prediction has no row in this generation.
    vision = c.ingest_tagging.vision
    with c.store.write() as tx:
        run = tx.connection.exec_driver_sql
        recipe = dict(
            version=1,
            fingerprint=fp,
            device="cpu",
            provider="fixture",
            dtype="float32",
            placement="CPU_ONLY",
            runtime_versions={"fixture": "1"},
            adapter_revision="1",
            runtime_parameters={},
        )
        rid = vision.register_execution_recipe(tx, recipe, fp)
        for i in range(128):
            aid = f"z{i:03}"
            run(
                "INSERT INTO assets(asset_id,sha256,format,width,height,created_at) VALUES(?,?,'PNG',1,1,'t')",
                (aid, checksum(aid)),
            )
            run(
                "INSERT INTO asset_files(file_id,library_id,normalized_path,asset_id,status) VALUES(?,'L',?,?,'AVAILABLE')",
                (aid, aid, aid),
            )
            run("INSERT INTO asset_visibility(asset_id,hidden) VALUES(?,0)", (aid,))
        for aid in ["sample", "z000"]:
            asset = {"asset_id": aid, "sha256": checksum(aid)}
            evidence = dict(
                asset_sha256=asset["sha256"],
                model_fingerprint=fp,
                preprocess_fingerprint=fp,
                dtype="<f4",
                layout="NCHW",
                shape=[1, 3, 32, 32],
            )
            evidence.update(cache_key=checksum(evidence), format_version=1, input_sha256=checksum("input"))
            record = vision.prepare_output(
                asset, fp, manifest, [0.0], input_evidence=evidence, execution_recipe_id=rid
            )
            vision.save(tx, record)
            c.tags.assignment(tx, "profile", aid, "READY", prediction_id=record["prediction_id"])
        pub = c.source_sets.pub
        cid = pub.save_chunk(
            tx,
            dict(
                input_hash="test",
                index=0,
                rows=[dict(asset_id="sample", confirmed={}, sources={sid: {"predicted": [], "ready": True}})],
            ),
        )
        generation = dict(
            input_hash="test",
            format_version=3,
            projection_id="proj",
            source_set_id=source_set,
            taxonomy_revision=c.store.revision(tx, "taxonomy"),
            prediction_revision=c.store.revision(tx, "prediction"),
            members=definition["members"],
            conflict_groups=[],
            source_headers={sid: dict(profile_id="profile", fingerprint=fp, policy_checksum=checksum({}))},
            confirmed_header={},
            coverage={},
            chunks=[cid],
            chunk_ends=["sample"],
            asset_count=1,
        )
        run(
            "UPDATE tag_projections SET taxonomy_revision=?,prediction_revision=?,data_json=?,checksum=?",
            (
                generation["taxonomy_revision"],
                generation["prediction_revision"],
                canonical(generation),
                checksum(generation),
            ),
        )
        seal = f"{pub.repo.read_integrity(tx)}:{checksum(generation)}"
        run("INSERT INTO app_state VALUES('tag_source_read_seal:proj',?)", (seal,))
    with c.store.read() as tx:
        before = list(tx.connection.connection.driver_connection.iterdump())
    for size in (8, 8, 32, 128):
        tracemalloc.start()
        try:
            page = preview(c, "L", limit=size, time_ms=500)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert page["pair_count"] == size, page
        assert [(r["state"], r["publication"]) for r in page["pairs"][:2]] == [
            ("READY", "COVERED"),
            ("READY", "GAP"),
        ], page["pairs"][:2]
        print("migrated batch", size, page["usage"], "peak", peak, "unknown", page["unknown_fraction"])
    with c.store.read() as tx:
        assert before == list(tx.connection.connection.driver_connection.iterdump())
    invalid_recipe = preview(c, "L", recipes={sid: "unknown"})
    assert {r["reason"] for r in invalid_recipe["pairs"]} == {"RECIPE_UNKNOWN"}
    with c.store.write() as tx:
        tx.connection.exec_driver_sql("DELETE FROM app_state WHERE name='tag_source_read_seal:proj'")
    unsigned = preview(c, "L")
    assert [(r["state"], r["publication"]) for r in unsigned["pairs"][:2]] == [
        ("READY", "UNKNOWN"),
        ("READY", "UNKNOWN"),
    ]
    with c.store.write() as tx:
        tx.connection.exec_driver_sql("INSERT INTO app_state VALUES('tag_source_read_seal:proj',?)", (seal,))
    with c.store.write() as tx:
        c.store.bump(tx, "prediction")
    behind = preview(c, "L")
    assert behind["pairs"][0]["publication"] == "UNKNOWN"
    with c.store.write() as tx:
        c.store.bump(tx, "taxonomy")
    assert preview(c, "L")["pairs"][0]["publication"] == "STALE_CONTEXT"
