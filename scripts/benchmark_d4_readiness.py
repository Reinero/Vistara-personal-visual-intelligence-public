"""Isolated synthetic query capacity/endurance gate. Never reads a user data_dir or real weights.

Materializes valid published fixtures through owner ports (full output files, observations,
chunk checksums and atomic commit). Fixture setup is NOT a claim about inference/build throughput.
Requests use the real HTTP application; busy load runs actual cached prediction jobs.
"""

import argparse
import copy
import hashlib
import json
import math
import platform
import tempfile
import threading
import time
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import psutil
from fastapi.testclient import TestClient
from PIL import Image

from pvi_core.bootstrap.container import build
from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.platform.config import Settings
from scripts.synthetic_encoder import SyntheticEncoder
from scripts.synthetic_tagger import register_synthetic_tagger
from services.api.app import create_app
from services.worker.main import run_worker

DIMS = [10861, 30877]  # Sizes documented in the existing WD/PixAI four-image reports, no real scores.
PREDICTED = 24


class FixtureTagger:
    def __init__(self, model):
        self.dim = model["output_dimension"]

    def predict(self, raw):
        import io

        with Image.open(io.BytesIO(raw)) as im:
            r, g, _ = im.convert("RGB").getpixel((0, 0))
        return scores(self.dim, r + 256 * g)


def scores(dim, i):
    return (
        [0.1, 0.9 if i % (2 if dim == DIMS[0] else 3) == 0 else 0.1]
        + [0.8] * (PREDICTED - 1)
        + [0.1] * (dim - PREDICTED - 1)
    )


def fixture(n):
    root = Path(tempfile.mkdtemp(prefix="pvi-d4-scale-"))
    source = root / "synthetic"
    source.mkdir()
    identities = {}
    for i in range(n):
        path = source / f"{i}.png"
        Image.new("RGB", (8, 8), (i % 256, i // 256, 90)).save(path)
        identities[hashlib.sha256(path.read_bytes()).hexdigest()] = i
    c = build(
        Settings(
            data_dir=root / "data",
            modules={"vision": True, "taxonomy": True, "vision_tagger": True, "collections": True},
            encoder={"weights_path": str(root / "synthetic-encoder"), "experimental": True},
        ),
        initialize=True,
        encoder_factory=SyntheticEncoder,
        tagger_factory=FixtureTagger,
    )
    with c.store.write() as tx:
        lib = c.assets.register(tx, str(source), "synthetic capacity")
        scan = c.workflows.queue(tx, lib["library_id"])
    run_worker(c, once=True)
    with c.store.read() as tx:
        job = c.jobs.get(tx, scan["job_id"])
        assert job["state"] == "SUCCEEDED", job
        assets = c.assets.tag_snapshot(tx)
        generation = job["checkpoint"]["generation_id"]
    c.search.activate(generation, 0)
    profiles, models = [], []
    for index, dim in enumerate(DIMS):
        model, _, _ = register_synthetic_tagger(
            c, root / str(index), dim, f"synthetic-capacity-{index}", f"capacity-{index}"
        )
        with c.store.write() as tx:
            model = {**c.taggers.manifest(tx, model["fingerprint"]), "fingerprint": model["fingerprint"]}
            p = c.tags.create_profile(
                tx,
                dict(
                    tagger_fingerprint=model["fingerprint"],
                    vocabulary_pack_version=f"capacity-{index}",
                    policy=dict(
                        thresholds={"general": 0.5},
                        enabled_categories=["general"],
                        mutual_exclusions=[],
                        margin=0,
                    ),
                ),
                model,
            )
        profiles.append(p)
        models.append(model)
    refs = [{}, {}]
    for offset in range(0, n, 100):
        prepared = []
        for asset in assets[offset : offset + 100]:
            for index, model in enumerate(models):
                row = c.taggers.prepare_output(
                    asset, model["fingerprint"], model, scores(DIMS[index], identities[asset["sha256"]])
                )
                prepared.append((index, asset, row))
        with c.store.write() as tx:
            for index, asset, row in prepared:
                saved = c.taggers.save(tx, row)
                refs[index][asset["asset_id"]] = saved
                c.tags.assignment(
                    tx,
                    profiles[index]["profile_id"],
                    asset["asset_id"],
                    "READY",
                    prediction_id=saved["prediction_id"],
                )
            c.store.bump(tx, "prediction")
        if offset % 1000 == 0:
            print(f"fixture outputs {offset + len(assets[offset : offset + 100])}/{n}", flush=True)
    with c.store.write() as tx:
        definition = c.source_sets.create(
            tx,
            dict(
                format_version=1,
                aggregation_version=1,
                conflict_groups=[],
                members=[dict(source_id=p["model_source_id"], profile_id=p["profile_id"]) for p in profiles],
            ),
        )
        frozen = c.source_sets.freeze(tx, definition["source_set_id"], activate=True)
        queued = c.source_sets.queue(tx, frozen)
    job = c.jobs.claim("synthetic-materializer")
    assert job["job_id"] == queued["job_id"]
    headers, patterns = {}, {}
    empty = dict(assets=[], corrections=[], concepts=[], prediction_revision=frozen["prediction_revision"])
    confirmed = c.tag_governance.compile(dict(**empty, profile=None, model=None, vocabulary=None), {})
    for index, s in enumerate(frozen["sources"]):
        index = DIMS.index(s["model"]["output_dimension"])
        sid = s["member"]["source_id"]
        common = dict(**empty, profile=s["profile"], model=s["model"], vocabulary=s["vocabulary"])
        headers[sid] = c.tag_governance.compile(common, {})
        sample = assets[0]
        patterns[sid] = {}
        for positive in (True, False):
            result = c.tag_governance.compile(
                {**common, "assets": [sample]},
                {
                    sample["asset_id"]: (
                        refs[index][sample["asset_id"]],
                        scores(DIMS[index], 0 if positive else 1),
                    )
                },
            )
            patterns[sid][positive] = result["assets"][sample["asset_id"]]
    chunks = []
    digest = checksum(frozen)
    for offset in range(0, n, 100):
        rows = []
        for asset in assets[offset : offset + 100]:
            aid = asset["asset_id"]
            values = {}
            for index, s in enumerate(frozen["sources"]):
                # frozen members are sorted by source ID; determine the dimension, not UI position.
                idx = DIMS.index(s["model"]["output_dimension"])
                sid = s["member"]["source_id"]
                ref = refs[idx][aid]
                positive = identities[asset["sha256"]] % (2 if idx == 0 else 3) == 0
                row = copy.deepcopy(patterns[sid][positive])
                for tag in row["predicted"]:
                    tag.update(prediction_id=ref["prediction_id"], observed_at=ref["created_at"])
                    tag["observation_id"] = str(
                        uuid5(NAMESPACE_URL, "pvi:model:" + ref["prediction_id"] + ":" + tag["label_id"])
                    )
                values[sid] = row
            fact = c.tag_governance.compile(
                dict(**{**empty, "assets": [asset]}, profile=None, model=None, vocabulary=None), {}
            )["assets"][aid]
            rows.append(dict(asset_id=aid, confirmed=fact, sources=values))
        chunk = dict(input_hash=digest, index=offset // 100, rows=rows)
        c.jobs.heartbeat(job["job_id"], job["lease_token"])
        with c.store.write() as tx:
            for batch in c.source_sets.pub.observation_batches(chunk, headers):
                c.source_sets.pub.materialize(tx, batch)
            chunks.append(c.source_sets.pub.save_chunk(tx, chunk))
            c.source_sets.pub.update_build(tx, queued["build_id"], {"chunks_json": canonical(chunks)})
    coverage = dict(
        total_assets=n,
        total_pairs=2 * n,
        ready_pairs=2 * n,
        all_sources_ready=n,
        any_source_ready=n,
        conflict_count=0,
        cross_source_rules_configured=False,
        sources=[
            dict(
                source_id=p["model_source_id"],
                READY=n,
                FAILED=0,
                UNSUPPORTED=0,
                UNPROCESSED=0,
                PENDING=0,
                RUNNING=0,
                STALE=0,
            )
            for p in profiles
        ],
    )
    with c.store.write() as tx:
        data = dict(
            format_version=3,
            source_set_id=frozen["source_set_id"],
            members=frozen["members"],
            source_headers=headers,
            confirmed_header=confirmed,
            chunks=chunks,
            asset_count=n,
            input_hash=digest,
            coverage=coverage,
            source_registry_revision=frozen["source_registry_revision"],
            previous_source_set_id=None,
        )
        version, revision = c.source_sets.pub.commit(tx, frozen, data, queued["build_id"], job["job_id"])
        c.jobs.checkpoint(
            tx, job["job_id"], job["lease_token"], dict(projection_id=version, activation_revision=revision)
        )
        c.jobs.finish(tx, job["job_id"], job["lease_token"], "SUCCEEDED")
    return c, root, assets, profiles, models


def open_fixture(root, n):
    root = root.resolve()
    if root.parent != Path(tempfile.gettempdir()).resolve() or not root.name.startswith("pvi-d4-scale-"):
        raise ValueError("Only this benchmark's disposable temporary fixture may be reused")
    c = build(
        Settings(
            data_dir=root / "data",
            modules={"vision": True, "taxonomy": True, "vision_tagger": True, "collections": True},
            encoder={"weights_path": str(root / "synthetic-encoder"), "experimental": True},
        ),
        encoder_factory=SyntheticEncoder,
        tagger_factory=FixtureTagger,
    )
    with c.store.read() as tx:
        libraries = c.assets.libraries(tx)
        if len(libraries) != 1 or Path(libraries[0]["root"]).resolve() != root / "synthetic":
            raise ValueError("Not a synthetic capacity library")
        assets = c.assets.tag_snapshot(tx)
        if len(assets) != n:
            raise ValueError("Fixture size mismatch")
        members = c.tags.sources.pointer(tx)["members"]
        profiles = [c.tags.profile(tx, m["profile_id"]) for m in members]
        models = [
            {**c.taggers.manifest(tx, p["fingerprint"]), "fingerprint": p["fingerprint"]} for p in profiles
        ]
        if {m["tagger_id"] for m in models} != {"synthetic-capacity-0", "synthetic-capacity-1"}:
            raise ValueError("Real models are forbidden")
    pairs = sorted(zip(profiles, models), key=lambda pair: DIMS.index(pair[1]["output_dimension"]))
    return c, root, assets, [p for p, _ in pairs], [m for _, m in pairs]


def measurement_source():
    root = Path(__file__).resolve().parents[1]
    paths = [p for folder in ("pvi_core", "services", "migrations") for p in (root / folder).rglob("*.py")]
    paths += [Path(__file__), root / "scripts/synthetic_tagger.py", root / "pyproject.toml", root / "uv.lock"]
    files = {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths)
    }
    return dict(sha256=checksum(files), files=files)


def evaluate_gate(report):
    expected = {
        f"{load}/{mode}" for load in ("idle", "busy") for mode in ("tags", "hybrid", "candidates", "preview")
    }
    endurance = report["endurance"]
    rss = endurance["rss_samples"]
    stable = len(rss) < 2 or rss[-1] <= rss[0] + max(64 * 1024**2, rss[0] * 0.1)
    return (
        set(report["results"]) == expected
        and report["samples"] >= 20
        and all(
            len(r["seconds"]) == report["samples"]
            and not r["errors"]
            and r["p95_seconds"] <= 3
            and (not key.startswith("busy/") or bool(set(r["running_jobs"]) & set(report["busy_jobs"])))
            for key, r in report["results"].items()
        )
        and not report["worker_errors"]
        and not endurance["errors"]
        and endurance["seconds"] >= report["requested_endurance_seconds"]
        and (not report["requested_endurance_seconds"] or endurance["requests"] >= 100 and len(rss) >= 2)
        and stable
        and report["peak_rss"] <= 2 * 1024**3
        and report["cancel"]["observed_running"]
        and report["cancel"]["state"] == "CANCELLED"
        and report["cancel"]["seconds"] <= 5
        and report["cancel"]["pointer_unchanged"]
    )


def main(n, samples, endurance, destination, reuse=None):
    provenance = measurement_source()
    setup = time.perf_counter()
    c, root, assets, profiles, models = open_fixture(reuse, n) if reuse else fixture(n)
    if reuse:
        # Resume only this guarded disposable fixture after a previous measurement process exited.
        # A new boot epoch lets the normal worker recover an interrupted cached-prediction lease.
        from sqlalchemy import text

        c.store.begin_epoch()
        for _ in range(100):
            with c.store.read() as tx:
                pending = tx.connection.execute(
                    text("SELECT COUNT(*) FROM jobs WHERE state IN ('QUEUED','RUNNING')")
                ).scalar_one()
            if not pending:
                break
            run_worker(c, once=True)
        else:
            raise RuntimeError("Synthetic fixture did not settle")
    report = dict(
        synthetic=True,
        assets=n,
        dimensions=DIMS,
        eligible_labels_per_source=PREDICTED,
        fixture="materialized valid publication; NOT an inference/build throughput measurement",
        setup_seconds=time.perf_counter() - setup,
        python=platform.python_version(),
        platform=platform.platform(),
        cpu=platform.processor(),
        ram=psutil.virtual_memory().total,
        transport="TestClient full API requests; excludes image transfer/network",
        samples=samples,
        results={},
        busy_jobs=[],
        worker_errors=[],
        peak_rss=0,
        passed=False,
        source=provenance,
        schema=c.store.schema_version(),
        requested_endurance_seconds=endurance,
        database_start_bytes=sum(p.stat().st_size for p in c.store.path.parent.glob("pvi.sqlite3*")),
        gates={
            "warm_p95_seconds": 3,
            "peak_rss_bytes": 2 * 1024**3,
            "cancel_seconds": 5,
            "rss_growth": "max(64MiB,10%) after first 20 endurance requests",
        },
        load_definition="idle=no benchmark worker; busy=fresh cached prediction jobs verified RUNNING and SUCCEEDED; other OS workloads are not controlled",
    )

    def checkpoint():
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(".tmp")
        temporary.write_text(json.dumps(report, indent=2), encoding="utf-8")
        temporary.replace(destination)

    checkpoint()
    stop = threading.Event()
    memory_stop = threading.Event()

    def memory():
        process = psutil.Process()
        while not memory_stop.wait(0.02):
            report["peak_rss"] = max(report["peak_rss"], process.memory_info().rss)

    monitor = threading.Thread(target=memory, daemon=True)
    monitor.start()
    active = [None]

    def busy():
        while not stop.is_set():
            try:
                with c.store.write() as tx:
                    p = c.tags.create_profile(
                        tx,
                        dict(
                            tagger_fingerprint=models[0]["fingerprint"],
                            vocabulary_pack_version="capacity-0",
                            policy=profiles[0]["policy"],
                        ),
                        models[0],
                    )
                    catalog = c.store.revision(tx)
                    selected = dict(
                        purpose="PREDICT",
                        profile_id=p["profile_id"],
                        catalog_revision=catalog,
                        assets=assets[:8],
                        include_hidden=False,
                        library_ids=[],
                    )
                    q = c.tagging.queue_frozen_selection(
                        tx,
                        "workflows.tags.predict",
                        dict(profile_id=p["profile_id"], expected_catalog_revision=catalog),
                        selected,
                        None,
                        True,
                    )
                active[0] = q["job_id"]
                run_worker(c, once=True)
                with c.store.read() as tx:
                    state = c.jobs.get(tx, q["job_id"])["state"]
                if state != "SUCCEEDED":
                    raise RuntimeError(state)
                report["busy_jobs"].append(q["job_id"])
                active[0] = None
            except Exception as exc:
                report["worker_errors"].append(str(exc))
                stop.set()

    base = dict(
        query_schema_version=3,
        label_scope="PREDICTED",
        prediction_scope=dict(selection="ALL_ACTIVE", source_ids=[], support="ANY"),
    )
    union = sum(i % 2 == 0 or i % 3 == 0 for i in range(n))
    with TestClient(create_app(c, "capacity")) as api:
        api.headers.update({"Authorization": "Bearer capacity"})

        def request(mode):
            if mode == "tags":
                return api.post("/api/search/tags", json={**base, "tag_query": "raw_tag:test_shape"})
            if mode == "hybrid":
                return api.post(
                    "/api/search/hybrid",
                    json={
                        **base,
                        "text": "synthetic blue",
                        "filter_query": "raw_tag:test_shape",
                        "tag_query": "NOT raw_tag:blue_sky",
                    },
                )
            if mode == "candidates":
                return api.post(
                    "/api/query/suggestions",
                    json={**base, "field": "raw_tag", "q": "", "scope": "all_known", "limit": 20},
                )
            return api.post("/api/query/preview", json={**base, "text": "raw_tag:test_shape"})

        def one(mode):
            start = time.perf_counter()
            response = request(mode)
            elapsed = time.perf_counter() - start
            data = response.json()
            error = data.get("error", {}).get("code")
            if response.status_code != 200 or data.get("count_status") == "UNAVAILABLE":
                error = error or data.get("reason_code") or str(response.status_code)
            if not error and mode != "candidates" and data.get("count") != union:
                error = "CARDINALITY_MISMATCH"
            if not error and mode == "candidates":
                for item in data["items"]:
                    expected = (
                        union
                        if item["canonical_value"] == "test_shape"
                        else n
                        if item["canonical_value"] in {f"label_{i}" for i in range(2, PREDICTED + 1)}
                        else 0
                    )
                    if item["match_count"] != expected:
                        error = "CANDIDATE_COUNT_MISMATCH"
            observed = None
            observed_identity = active[0]
            if observed_identity:
                with c.store.read() as tx:
                    job = c.jobs.get(tx, observed_identity)
                    observed = job["job_id"] if job["state"] == "RUNNING" else None
            return elapsed, error, observed

        cold, error, _ = one("tags")
        report["cold_projection_read"] = {
            "seconds": cold,
            "error": error,
            "definition": "first query in a fresh app instance; OS filesystem cache not flushed",
        }
        for load in ("idle", "busy"):
            worker = threading.Thread(target=busy, daemon=True) if load == "busy" else None
            if worker:
                worker.start()
            for mode in ("tags", "hybrid", "candidates", "preview"):
                cold, error, _ = one(mode)
                times = []
                errors = []
                running = set()
                for _ in range(samples):
                    elapsed, error, observed = one(mode)
                    times.append(elapsed)
                    if error:
                        errors.append(error)
                    if observed:
                        running.add(observed)
                report["results"][f"{load}/{mode}"] = dict(
                    first_request_seconds=cold,
                    seconds=times,
                    p95_seconds=sorted(times)[math.ceil(0.95 * len(times)) - 1],
                    errors=errors,
                    running_jobs=sorted(running),
                )
                print(load, mode, report["results"][f"{load}/{mode}"]["p95_seconds"], errors[:2], flush=True)
                checkpoint()
            if worker:
                start = time.monotonic()
                count = 0
                errors = []
                memory_samples = []
                while time.monotonic() - start < endurance:
                    _, error, _ = one("hybrid")
                    count += 1
                    if error:
                        errors.append(error)
                    if count % 20 == 0:
                        memory_samples.append(psutil.Process().memory_info().rss)
                        print(
                            "endurance",
                            round(time.monotonic() - start),
                            count,
                            "errors",
                            len(errors),
                            flush=True,
                        )
                        report["endurance_progress"] = dict(
                            seconds=time.monotonic() - start,
                            requests=count,
                            errors=len(errors),
                            rss=memory_samples[-1],
                        )
                        checkpoint()
                report["endurance"] = dict(
                    seconds=time.monotonic() - start,
                    requests=count,
                    errors=errors,
                    rss_samples=memory_samples,
                )
                stop.set()
                worker.join(60)
                if worker.is_alive():
                    report["worker_errors"].append("WORKER_NOT_SETTLED")
        # Cancel an actually RUNNING source rebuild; never allow it to publish.
        with c.store.write() as tx:
            before = c.tags.sources.pointer(tx)
            queued = c.source_sets.rebuild(tx)
        worker = threading.Thread(target=lambda: run_worker(c, once=True), daemon=True)
        worker.start()
        until = time.monotonic() + 10
        while time.monotonic() < until:
            with c.store.read() as tx:
                state = c.jobs.get(tx, queued["job_id"])["state"]
            if state == "RUNNING":
                break
            time.sleep(0.01)
        t = time.perf_counter()
        with c.store.write() as tx:
            c.jobs.cancel(tx, queued["job_id"])
        worker.join(30)
        with c.store.read() as tx:
            final = c.jobs.get(tx, queued["job_id"])
            report["cancel"] = dict(
                observed_running=state == "RUNNING",
                state=final["state"],
                seconds=time.perf_counter() - t,
                pointer_unchanged=c.tags.sources.pointer(tx) == before,
            )
            assert not c.retrieval_plans.repo.rows(tx, "consumptions")
    memory_stop.set()
    monitor.join()
    report["database_bytes"] = sum(p.stat().st_size for p in c.store.path.parent.glob("pvi.sqlite3*"))
    report["output_bytes"] = sum(p.stat().st_size for p in (root / "data/tag-predictions").glob("*.json"))
    report["database_growth_bytes"] = report["database_bytes"] - report["database_start_bytes"]
    report["source_unchanged"] = measurement_source()["sha256"] == provenance["sha256"]
    report["passed"] = evaluate_gate(report) and report["source_unchanged"]
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, indent=2), encoding="utf-8")
    c.store.engine.dispose()
    print("REPORT", destination, "PASS", report["passed"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--assets", type=int, choices=[100, 1000, 10000], required=True)
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--endurance-seconds", type=int, default=0)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reuse-synthetic-root", type=Path)
    args = parser.parse_args()
    main(args.assets, args.samples, args.endurance_seconds, args.output, args.reuse_synthetic_root)
