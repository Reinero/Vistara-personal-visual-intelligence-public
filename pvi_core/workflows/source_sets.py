"""D2 composition: immutable snapshots, resumable chunks, and atomic pointer CAS."""

import errno
import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import tempfile
import time
from contextlib import closing, nullcontext
from dataclasses import replace
from hashlib import file_digest
from itertools import chain, groupby, islice
from operator import itemgetter
from pathlib import Path
from traceback import extract_tb

import psutil

from pvi_core.kernel.confirmed_initialization import VERSION as INIT_VERSION
from pvi_core.kernel.confirmed_initialization import validate_input
from pvi_core.kernel.tag_types import canonical, checked, checksum, require
from pvi_core.kernel.types import PVIError, now, uid
from pvi_core.platform.file_safety import directory_guard, has_link
from pvi_core.platform.windows_memory import commit_headroom
from pvi_core.taxonomy.source_input_artifact import prepare as prepare_input
from pvi_core.taxonomy.source_publication import SourcePublications
from pvi_core.taxonomy.tag_index_storage import ROOT as POSTINGS_ROOT
from pvi_core.taxonomy.tag_index_storage import write_postings
from pvi_core.workflows.browse_tag_masks import PublishedMasks
from pvi_core.workflows.source_delta import SourceDelta, recipe_digest
from pvi_core.workflows.tag_publication_pending import PURPOSE as AUTO_PUBLICATION
from pvi_core.workflows.tag_publication_pending import acknowledge, authorized_sources
from pvi_core.workflows.tag_publication_scope import MAX_FROZEN_ASSETS, bounded_publication_assets
from pvi_core.workflows.tagging import PREDICT

KIND = "workflows.tags.source_set_build"
BUILD = "source-publication-v1"
STABLE_CHUNK_MIN_ASSETS = 100
CHUNK_OBSERVATION_BUDGET = 1_000_000
PUBLICATION_DISK_RESERVE = 8 * 1024**3
PUBLICATION_COMMIT_RESERVE = 256 * 1024**2
SOURCE_PUBLICATION_ASSETS = 1_000_001
MIN_PERSISTED_POSTINGS_ASSETS = 50_000
COVERAGE_STATES = ("READY", "FAILED", "UNSUPPORTED", "UNPROCESSED", "PENDING", "RUNNING", "STALE")


class OrderedAssetRows:
    def __init__(self, rows):
        self.rows = iter(sorted(rows, key=itemgetter("asset_id")))
        self.current = next(self.rows, None)

    def take(self, asset_id):
        selected = None
        while self.current is not None and self.current["asset_id"] <= asset_id:
            if self.current["asset_id"] == asset_id:
                selected = self.current
            self.current = next(self.rows, None)
        return selected


class SourceSetWorkflows:
    def __init__(self, store, assets, jobs, vision, tags, governance, tagging):
        self.store, self.assets, self.jobs, self.vision, self.tags, self.g, self.tagging = (
            store,
            assets,
            jobs,
            vision,
            tags,
            governance,
            tagging,
        )
        self.pub = SourcePublications(tags)
        self.secret = secrets.token_bytes(32)

    def create(self, tx, definition, persist=True):
        self.tags.available()
        require(
            set(definition) == {"format_version", "aggregation_version", "members", "conflict_groups"}
            and definition["format_version"] == definition["aggregation_version"] == 1,
            "VALIDATION_ERROR",
            status=422,
        )
        members = definition["members"]
        require(1 <= len(members) <= 2, "SOURCE_SET_LIMIT", status=422)
        require(
            len({m["source_id"] for m in members}) == len(members)
            and len({m["profile_id"] for m in members}) == len(members),
            "SOURCE_BINDING_INVALID",
            status=422,
        )
        weights = set()
        fps = set()
        for m in members:
            source = self.tags.sources.get(tx, m["source_id"])
            require(source["state"] == "AVAILABLE", "SOURCE_SCOPE_UNAVAILABLE")
            p = self.tags.profile(tx, m["profile_id"])
            require(p["model_source_id"] == m["source_id"], "SOURCE_BINDING_INVALID", status=422)
            model = self.vision.manifest(tx, p["fingerprint"])
            require(
                p["fingerprint"] not in fps and model["weights"]["sha256"] not in weights,
                "DUPLICATE_MODEL_SOURCE",
                status=422,
            )
            fps.add(p["fingerprint"])
            weights.add(model["weights"]["sha256"])
        groups = definition["conflict_groups"]
        require(len(groups) <= 128, "VALIDATION_ERROR", status=422)
        seen = set()
        for group in groups:
            require(
                2 <= len(group) <= 8 and len(set(group)) == len(group) and (not seen.intersection(group)),
                "VALIDATION_ERROR",
                status=422,
            )
            for cid in group:
                self.g.concept(tx, cid)
            seen.update(group)
        d = {
            **definition,
            "members": sorted(members, key=lambda m: m["source_id"]),
            "conflict_groups": sorted((sorted(g) for g in groups)),
        }
        identity = checksum(d)
        existing = self.tags.sources.definition_records(tx, source_set_id=identity)
        if not existing and persist:
            self.tags.sources.add_definition(
                tx,
                dict(
                    source_set_id=identity, definition_json=canonical(d), checksum=identity, created_at=now()
                ),
            )
        if existing:
            self.tags.sources.definition(tx, identity)
        return {
            "source_set_id": identity,
            "definition": d,
            "checksum": identity,
            "created": not bool(existing),
        }

    def freeze(self, tx, sid, activate=False, required=None, confirm_partial=True, deactivate=False,
               *, omit_unprocessed=False, automatic=False, publication_runs=None):
        self.tags.available()
        pointer = self.tags.sources.pointer(tx)
        definition = self.tags.sources.definition(tx, sid) if sid else None
        if definition:
            require(
                self.create(tx, definition, False)["source_set_id"] == sid, "SOURCE_SET_INVALID", status=503
            )
        members = definition["members"] if definition else []
        catalog = self.assets.tag_snapshot(tx)
        sources = []
        for m in members:
            p = self.tags.profile(tx, m["profile_id"])
            model = self.vision.manifest(tx, p["fingerprint"])
            assignments = self.tags.assignment_records(tx, p["profile_id"])
            refs = self.vision.publication_outputs(tx, p, assignments)
            sources.append(
                dict(
                    member=m,
                    profile=p,
                    model=model,
                    vocabulary=self.tags.vocabulary(tx, p["vocabulary_version"]),
                    outputs=refs,
                    assignments=assignments,
                )
            )
        if automatic:
            sources = authorized_sources(self, tx, dict(
                expected_projection_id=pointer["projection_id"], sources=sources,
                source_set_id=sid, activation_revision=pointer["activation_revision"],
            ), publication_runs)
        corrections = self.g.history(tx, all_scopes=True)
        assets = bounded_publication_assets(
            catalog, required or (), corrections, sources, max_material=SOURCE_PUBLICATION_ASSETS,
            omit_unprocessed=omit_unprocessed,
        )
        if len(assets) > 100_000:
            records = len(assets) + len(required if required is not None else assets) + len(corrections)
            records += sum(len(source["outputs"]) + len(source["assignments"]) for source in sources)
            reserve = 4 * 1024**3
            require(
                records * 1536 <= min(8 * 1024**3, psutil.virtual_memory().available - reserve),
                "SOURCE_PUBLICATION_CAPACITY_EXCEEDED",
                "当前内存余量不足以校验冻结来源输入。",
                status=409,
            )
        implicit_unprocessed = len(catalog) - len(assets) if required is None else 0
        return dict(
            build_version=BUILD,
            source_set_id=sid,
            definition=definition,
            members=members,
            sources=sources,
            assets=assets,
            concepts=self.g.concepts(tx),
            corrections=corrections,
            prediction_revision=self.store.revision(tx, "prediction"),
            catalog_revision=self.store.revision(tx),
            taxonomy_revision=self.store.revision(tx, "taxonomy"),
            source_registry_revision=self.store.revision(tx, "source_registry"),
            activation_revision=pointer["activation_revision"],
            expected_projection_id=pointer["projection_id"],
            previous_source_set_id=pointer["source_set_id"],
            activate=activate,
            deactivate=deactivate,
            required=assets if required is None else required,
            **({"implicit_unprocessed": implicit_unprocessed} if implicit_unprocessed else {}),
            confirm_partial=confirm_partial,
        )

    def _selection(self, tx, data):
        ids = data.get("asset_ids")
        scope = data.get("library_scope")
        include = data.get("include_hidden", False)
        if ids is None:
            libs = scope["ids"] if scope["mode"] == "FIXED_IDS" else []
            selected = self.assets.source_publication_selection(
                tx, libs, include, SOURCE_PUBLICATION_ASSETS + 1
            )
            require(len(selected) <= SOURCE_PUBLICATION_ASSETS, "SELECTION_TOO_LARGE", status=413)
            require(selected, "SELECTION_EMPTY", status=422)
            return selected
        info = self.assets.annotation_availability(tx, ids)
        require(all((i in info for i in ids)), "NOT_FOUND", status=404)
        selected = [
            {"asset_id": i, "sha256": info[i]["sha256"]}
            for i in sorted(set(ids))
            if info[i]["readable"] and (include or not info[i]["hidden"])
        ]
        require(selected, "SELECTION_EMPTY", status=422)
        return selected

    def preview(self, sid, data, deactivate=False):
        with self.store.read() as tx:
            required = self._selection(tx, data) if not deactivate else self.assets.tag_snapshot(tx)
            frozen = self.freeze(tx, sid, required=required, deactivate=deactivate)
            coverage = self.coverage(frozen, required, tx=tx)
        record = dict(
            action="DEACTIVATE_ALL" if deactivate else "SOURCE_SET",
            source_set_id=sid,
            required=required,
            include_hidden=data.get("include_hidden", False),
            library_ids=data.get("library_scope", {}).get("ids", []),
            expires_at=time.time() + 3600,
            **{
                k: frozen[k]
                for k in (
                    "catalog_revision",
                    "taxonomy_revision",
                    "source_registry_revision",
                    "activation_revision",
                    "expected_projection_id",
                )
            },
        )
        folder = self.tagging.root / "staging" / "source-selections"
        folder.mkdir(parents=True, exist_ok=True)
        identity = uid()
        (folder / (identity + ".json")).write_text(canonical(record), encoding="utf-8")
        signature = hmac.new(self.secret, (identity + checksum(record)).encode(), hashlib.sha256).hexdigest()
        return {
            "selection_id": identity + "." + signature,
            "source_set_id": sid,
            "coverage": coverage,
            **{
                k: record[k]
                for k in ("expires_at", "catalog_revision", "activation_revision", "expected_projection_id")
            },
        }

    def selection(self, token):
        from uuid import UUID

        try:
            identity, signature = token.split(".")
            UUID(identity)
            record = json.loads(
                (self.tagging.root / "staging" / "source-selections" / (identity + ".json")).read_text(
                    encoding="utf-8"
                )
            )
            expected = hmac.new(
                self.secret, (identity + checksum(record)).encode(), hashlib.sha256
            ).hexdigest()
            require(
                hmac.compare_digest(signature, expected) and record["expires_at"] > time.time(),
                "SELECTION_STALE",
            )
            return record
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise PVIError("SELECTION_STALE", "来源预览已过期或损坏", 409) from exc

    def coverage(self, frozen, required, *, tx=None):
        with (
            self.store.read() if tx is None else nullcontext(tx) as read,
            closing(self.vision.pack_readers()) as packs,
        ):
            try:
                return self._coverage(read, frozen, required, packs)
            except MemoryError as exc:
                raise PVIError("SOURCE_PUBLICATION_CAPACITY_EXCEEDED", "内存不足以核验当前来源范围。", 409) from exc

    def _coverage(self, tx, frozen, required, packs):
        per, sources = [], []
        events = {}
        for e in frozen["corrections"]:
            events.setdefault(e["asset_id"], []).append(e)
        for source in frozen["sources"]:
            validate = self.vision.output_validator(tx, source["profile"]["fingerprint"], packs=packs)
            counts = dict(source_id=source["member"]["source_id"], **dict.fromkeys(COVERAGE_STATES, 0))
            per.append(counts)
            sources.append((source, validate, OrderedAssetRows(source["outputs"]),
                            OrderedAssetRows(source["assignments"]), counts))
        groups = frozen["definition"]["conflict_groups"] if frozen["definition"] else []
        ordered = (list(rows)[-1] for _, rows in groupby(sorted(required, key=itemgetter("asset_id")),
                                                        key=itemgetter("asset_id")))
        total = all_ready = any_ready = conflict_count = 0
        while batch := list(islice(ordered, 16)):
            total += len(batch)
            completed = dict.fromkeys((asset["asset_id"] for asset in batch), 0)
            compiled_by_source = []
            for source, validate, refs, states, counts in sources:
                assets, outputs, corrections = [], {}, []
                for asset in batch:
                    aid = asset["asset_id"]
                    row = refs.take(aid)
                    assignment = states.take(aid)
                    state = assignment["state"] if assignment else "UNPROCESSED"
                    require(state != "READY" or row is not None, "TAG_ARTIFACT_INVALID")
                    counts["READY" if row else state] += 1
                    if row:
                        outputs[aid] = (row, validate(row, asset)["scores"])
                        assets.append(asset)
                        corrections.extend(events.get(aid, ()))
                        completed[aid] += 1
                if not outputs:
                    continue
                compiled_by_source.append(self.g.compile(
                    dict(
                        profile=source["profile"],
                        model=source["model"],
                        vocabulary=source["vocabulary"],
                        assets=assets,
                        corrections=corrections,
                        concepts=frozen["concepts"],
                        prediction_revision=frozen["prediction_revision"],
                    ),
                    outputs,
                    per_asset_budget=True,
                )["assets"])
            for aid, value in completed.items():
                all_ready += bool(per and value == len(per))
                any_ready += bool(value)
                views = {i: compiled[aid] for i, compiled in enumerate(compiled_by_source) if aid in compiled}
                conflict_count += bool(any(view["conflict_raw"] for view in views.values())
                                       or (groups and self.pub.conflicting_concepts(views, groups)))
        count = len(per)
        return dict(
            total_assets=total,
            total_pairs=total * count,
            ready_pairs=sum(r["READY"] for r in per),
            all_sources_ready=all_ready,
            any_source_ready=any_ready,
            sources=per,
            conflict_count=conflict_count,
            cross_source_rules_configured=bool(groups),
        )

    def queue(self, tx, frozen, *, purpose=None):
        if purpose == AUTO_PUBLICATION:
            frozen = frozen | {"sources": authorized_sources(self, tx, frozen)}
        return self._queue(tx, frozen["source_set_id"], prepare_input(self.vision.root, frozen), purpose=purpose)

    def _queue(self, tx, source_set_id, prepared, *, purpose=None, review_token=None):
        payload, digest, pages, artifact = prepared
        bid = uid()
        payload_fields = {"build_id": bid, **({"purpose": purpose} if purpose else {})}
        if purpose == "manual_tag_review":
            require(review_token, "PUBLICATION_REVIEW_REQUIRED")
            payload_fields.update(payload_version=2, review_token=review_token)
        job = self.jobs.submit_tagging(tx, KIND, payload_fields)
        self.pub.add_build(
            tx,
            dict(
                build_id=bid,
                job_id=job["job_id"],
                input_json=payload,
                checksum=digest,
                chunks_json="[]",
                state="QUEUED",
                projection_id=None,
                created_at=now(),
                input_artifact=artifact,
            ),
            pages,
        )
        return dict(
            build_id=bid,
            job_id=job["job_id"],
            state=job["state"],
            target_source_set_id=source_set_id,
        )

    def activate(self, tx, sid, data, deactivate=False):
        return self.queue(tx, self._freeze_activation(tx, sid, data, deactivate))

    def prepare_activation(self, sid, data, deactivate=False):
        with self.store.read() as tx:
            frozen = self._freeze_activation(tx, sid, data, deactivate)
            revisions = self._assignment_revisions(tx, frozen)
        return frozen, prepare_input(self.vision.root, frozen), revisions

    def prepare_rebuild(self, *, omit_unprocessed=False, automatic=False):
        with self.store.read() as tx:
            frozen = self.freeze(tx, self.tags.sources.pointer(tx)["source_set_id"],
                                 omit_unprocessed=omit_unprocessed, automatic=automatic)
            revisions = self._assignment_revisions(tx, frozen)
        return frozen, prepare_input(self.vision.root, frozen), revisions

    def _assignment_revisions(self, tx, frozen):
        return {member["profile_id"]: self.pub.repo.assignment_integrity(tx, member["profile_id"])
                for member in frozen["members"]}

    def accept_activation(self, tx, prepared, *, purpose=None):
        frozen, encoded, revisions = prepared
        pointer = self.tags.sources.pointer(tx)
        require(
            pointer["activation_revision"] == frozen["activation_revision"]
            and pointer["projection_id"] == frozen["expected_projection_id"]
            and pointer["source_set_id"] == frozen["previous_source_set_id"],
            "SOURCE_SET_CONFLICT",
        )
        for key in ("catalog", "taxonomy", "source_registry", "prediction"):
            require(self.store.revision(tx, key) == frozen[key + "_revision"], "SELECTION_STALE")
        require(all(self.pub.repo.assignment_integrity(tx, profile) == revision
                    for profile, revision in revisions.items()), "SELECTION_STALE")
        return self._queue(tx, frozen["source_set_id"], encoded, purpose=purpose,
                           review_token=frozen.get("manual_review", {}).get("token"))

    def _freeze_activation(self, tx, sid, data, deactivate):
        selection = self.selection(data["selection_id"])
        pointer = self.tags.sources.pointer(tx)
        require(
            selection["action"] == ("DEACTIVATE_ALL" if deactivate else "SOURCE_SET")
            and selection["source_set_id"] == sid,
            "SELECTION_STALE",
        )
        require(
            pointer["activation_revision"]
            == data["expected_activation_revision"]
            == selection["activation_revision"]
            and pointer["projection_id"]
            == data["expected_projection_id"]
            == selection["expected_projection_id"],
            "SOURCE_SET_CONFLICT",
        )
        for key in ("catalog", "taxonomy", "source_registry"):
            require(selection[key + "_revision"] == self.store.revision(tx, key), "SELECTION_STALE")
        f = self.freeze(tx, sid, True, selection["required"], data.get("confirm_partial", False), deactivate)
        coverage = self.coverage(f, selection["required"], tx=tx)
        require(
            f["confirm_partial"] or coverage["ready_pairs"] == coverage["total_pairs"],
            "PREDICTION_COVERAGE_INCOMPLETE",
        )
        return f

    def current_format3(self, tx):
        p = self.tags.sources.pointer(tx)
        h = self.pub.projection_header(tx, p["projection_id"]) if p["projection_id"] else None
        return bool(h and h["format_version"] == 3)

    def rebuild(self, tx, *, purpose=None):
        # A maintenance refresh (e.g. cleanup) is not approval for unrelated predictions.
        pointer = self.tags.sources.pointer(tx)
        frozen = self.freeze(tx, pointer["source_set_id"], automatic=bool(pointer["source_set_id"]))
        return self.queue(tx, frozen, purpose=purpose)

    def summary(self, tx, bid):
        row = self.pub.build(tx, bid)
        job = self.jobs.get(tx, row["job_id"])
        f = checked(row["input_json"], row["checksum"])
        return {
            "build_id": bid,
            "job_id": job["job_id"],
            "state": "SUPERSEDED" if row["state"] == "SUPERSEDED" else job["state"],
            "target_source_set_id": f["source_set_id"],
            "projection_id": row["projection_id"],
            "checkpoint": job["checkpoint"],
            "error": job["error"],
        }

    def validate_context(self, tx, f):
        validate_input(f)
        if f["build_version"] == INIT_VERSION:
            from pvi_core.workflows.confirmed_initialization import ConfirmedInitialization

            self.tags.available()
            require(
                ConfirmedInitialization(self).context(tx) == f["initialization_guard"]["expected_context"],
                "SUPERSEDED",
            )
        pointer = self.tags.sources.pointer(tx)
        require(
            pointer["activation_revision"] == f["activation_revision"]
            and pointer["projection_id"] == f["expected_projection_id"]
            and (pointer["source_set_id"] == f["previous_source_set_id"]),
            "SUPERSEDED",
        )
        for key in ("catalog", "taxonomy", "source_registry"):
            require(
                self.store.revision(tx, key) == f[key + "_revision"],
                "SELECTION_STALE" if key == "catalog" else "SUPERSEDED",
            )
        for m in f["members"]:
            require(
                self.tags.sources.get(tx, m["source_id"])["state"] == "AVAILABLE", "SOURCE_SCOPE_UNAVAILABLE"
            )

    def compute(self, job, f, row, guard, *, reuse=None):
        with closing(self.vision.pack_readers()) as packs:
            return self._compute(job, f, row, guard, packs, reuse=reuse)

    def _chunk_outputs(self, source, refs, assets, packs, manifests=None):
        selected = [(asset, refs[asset["asset_id"]]) for asset in assets if asset["asset_id"] in refs]
        if not selected:
            return {}
        with self.store.read() as tx:
            validate = self.vision.output_validator(
                tx, source["profile"]["fingerprint"], packs=packs, manifests=manifests
            )
            ordered = packs.read_order(selected)
            scores = {asset["asset_id"]: validate(ref, asset)["scores"] for asset, ref in ordered}
            return {asset["asset_id"]: (ref, scores[asset["asset_id"]]) for asset, ref in selected}

    def _compute(self, job, f, row, guard, packs, *, reuse=None):
        templates = {}
        manifests = {}
        sources = []
        empty = dict(
            assets=[],
            assignments=[],
            corrections=f["corrections"],
            concepts=f["concepts"],
            prediction_revision=f["prediction_revision"],
        )
        confirmed_f = {**empty, "profile": None, "model": None, "vocabulary": None}
        confirmed_header = self.g.compile(confirmed_f, {})
        for source in f["sources"]:
            sf = {**empty, **{k: source[k] for k in ("profile", "model", "vocabulary")}}
            templates[source["member"]["source_id"]] = self.g.compile(sf, {})
            sources.append(
                (
                    source,
                    sf,
                    OrderedAssetRows(source["outputs"]),
                    OrderedAssetRows(source["assignments"]),
                )
            )
        from pvi_core.taxonomy.source_publication import stable_chunk

        chunks = json.loads(row["chunks_json"])
        stable = f["build_version"] == BUILD and (
            len(f["assets"]) >= STABLE_CHUNK_MIN_ASSETS or (reuse is not None and bool(f["assets"]))
        )
        reusable = {}
        prior_receipts = {}
        receipts = {}
        delta = None
        recipe = recipe_digest(f)
        with self.store.read() as tx:
            certified = frozenset()
            if reuse is not None:
                reuse["integrity"] = self.pub.repo.read_integrity(tx)
                certified = self.pub.sealed_members(tx, f.get("expected_projection_id"))
            if chunks:
                stable = stable_chunk(self.pub.chunk(tx, chunks[0]))
            if stable and f.get("expected_projection_id"):
                previous = self.pub.projection_record(tx, f["expected_projection_id"])
                data = checked(previous["data_json"], previous["checksum"])
                if data.get("chunk_storage") == "stable-v1":
                    if (certified and data.get("chunk_ends") and data.get("input_hash")
                            and data["asset_count"] <= MAX_FROZEN_ASSETS):
                        delta = SourceDelta(self.pub, data, recipe, reuse.setdefault("dependencies", set()))
                    for cid in data["chunks"]:
                        if cid in certified and (receipt := data.get("reuse_directory", {}).get(cid)):
                            reusable[receipt["input_hash"]] = cid
                            prior_receipts[cid] = receipt
                        elif delta is None:
                            old = self.pub.chunk(tx, cid)
                            reusable[old["input_hash"]] = cid
        if reuse is not None:
            reuse["empty_reason"] = ("SMALL_SCOPE" if not stable else "NO_VERIFIED_BASE" if not certified
                                     else "NO_MATCHING_INPUT")
        layout = []
        start = 0
        for offset, asset in enumerate(f["assets"], 1):
            boundary = (int(checksum(asset["asset_id"])[-2:], 16) < 32 if stable else False)
            if offset - start == 100 or boundary:
                layout.append((start, offset))
                start = offset
        if start < len(f["assets"]):
            layout.append((start, len(f["assets"])))

        require(
            isinstance(chunks, list)
            and len(chunks) <= len(layout)
            and all(isinstance(cid, str) for cid in chunks),
            "TAG_ARTIFACT_INVALID",
        )
        facts = {}
        for e in f["corrections"]:
            facts.setdefault(e["asset_id"], []).append(e)
        required = {asset["asset_id"] for asset in f["required"]}
        counts = {sid: dict(source_id=sid, **dict.fromkeys(COVERAGE_STATES, 0)) for sid in templates}
        rules = f["definition"]["conflict_groups"] if f["definition"] else []
        seen = all_ready = any_ready = conflict_count = 0
        batched = reuse is not None
        persisted = len(chunks)
        rebuilt_chunks = 0
        checked_predictions = 0
        reused_chunks = 0
        direct_chunks = 0
        reused_pairs = 0
        retain_receipts = reuse is not None and stable and len(required) == len(f["assets"])
        pending_observations = []
        pending_chunks = []

        def checkpoint(tx, end):
            nonlocal persisted
            if batched:
                self.pub.append_checkpoints(tx, row["build_id"], chunks, persisted)
            else:
                self.pub.append_checkpoint(tx, row["build_id"], chunks)
            prediction = {}
            if job["kind"] == PREDICT:
                previous = self.jobs.get(tx, job["job_id"])["checkpoint"]
                recorded = previous.get("prediction_progress")
                if recorded is None and previous.get("stage") == "PREDICT":
                    recorded = {key: previous[key] for key in ("processed", "total", "succeeded", "failed")
                                if key in previous}
                prediction = {
                    "prediction_progress": recorded,
                    "search_updated": previous.get("search_updated", False),
                    "defer_interim_publication": previous.get("defer_interim_publication", False),
                }
            self.jobs.checkpoint(tx, job["job_id"], job["lease_token"], {
                **prediction, "processed": end, "total": len(f["assets"]), "chunks": len(chunks),
                "stage": "BUILD", **({
                    "rebuilt_chunks_this_run": rebuilt_chunks, "certified_reused_chunks": reused_chunks,
                    "prediction_artifacts_checked": checked_predictions,
                    "coverage_assets": len(required) + f.get("implicit_unprocessed", 0),
                    "directory_reused_chunks": direct_chunks,
                    "total_chunks": len(layout),
                    "reused_source_rows": reused_pairs,
                    **({"index_scope_reason": reuse["empty_reason"]}
                       if reuse and end == len(f["assets"]) and rebuilt_chunks and not reused_chunks else {}),
                } if batched else {}),
            })
            persisted = len(chunks)

        def flush(end):
            if len(chunks) == persisted:
                return
            self._check_commit_headroom()
            if pending_observations:
                require(shutil.disk_usage(self.store.path.parent).free >= PUBLICATION_DISK_RESERVE,
                        "DISK_FULL", status=409)
            with self.store.write() as tx:
                self.jobs.guard(tx, job["job_id"], job["lease_token"])
                self.validate_context(tx, f)
                for batch in pending_observations:
                    self.pub.materialize(tx, batch)
                for cid, encoded in pending_chunks:
                    require(self.pub.save_encoded_chunk(tx, encoded) == cid, "TAG_ARTIFACT_INVALID")
                checkpoint(tx, end)
            pending_chunks.clear()
            pending_observations.clear()

        for index, (offset, end) in enumerate(layout):
            guard()
            assets = f["assets"][offset:end]
            ids = [asset["asset_id"] for asset in assets]
            source_batches = [
                (source, sf, {aid: entry for aid in ids if (entry := refs.take(aid)) is not None},
                 {aid: entry for aid in ids if (entry := assignments.take(aid)) is not None})
                for source, sf, refs, assignments in sources
            ]
            assignments_by_source = {
                source["member"]["source_id"]: assignments for source, _, _, assignments in source_batches
            }
            corrections = [event for aid in ids for event in facts.get(aid, ())]
            input_hash = checksum([recipe, assets, corrections, [[refs, assignments]
                                  for _, _, refs, assignments in source_batches]]) if stable else row["checksum"]
            existing = chunks[index] if index < len(chunks) else reusable.get(input_hash)
            resumed = index < len(chunks)
            previous_receipt = prior_receipts.get(existing) if retain_receipts else None
            if previous_receipt:
                require(previous_receipt["input_hash"] == input_hash
                        and previous_receipt["first"] == ids[0]
                        and previous_receipt["last"] == ids[-1]
                        and previous_receipt["count"] == len(ids), "TAG_ARTIFACT_INVALID")
                reuse["chunks"].add(existing)
                reuse["spans"][existing] = (offset, end)
                reused_chunks += 1
                direct_chunks += 1
            elif existing:
                with self.store.read() as tx:
                    chunk = self.pub.chunk(tx, existing)
                require(
                    chunk["input_hash"] == input_hash
                    and stable_chunk(chunk) == stable
                    and chunk["index"] == (0 if stable else index)
                    and ([r["asset_id"] for r in chunk["rows"]] == [a["asset_id"] for a in assets]),
                    "TAG_ARTIFACT_INVALID",
                )
                require(
                    all(set(item["sources"]) == set(templates) for item in chunk["rows"]),
                    "TAG_ARTIFACT_INVALID",
                )
                if existing in certified:
                    reuse["chunks"].add(existing)
                    reused_chunks += 1
                else:
                    for source, _, refs, _ in source_batches:
                        guard()
                        sid = source["member"]["source_id"]
                        with self.store.read() as tx:
                            validate = self.vision.output_validator(
                                tx, source["profile"]["fingerprint"], packs=packs
                            )
                            for asset, item in zip(assets, chunk["rows"], strict=True):
                                ref = refs.get(asset["asset_id"])
                                if ref is None:
                                    continue
                                checked_predictions += 1
                                if stable:
                                    self.vision.verify_reused_output(
                                        ref, asset, source["profile"]["fingerprint"], packs=packs, validate=validate
                                    )
                                else:
                                    validate(ref, asset)
                                require(
                                    all(
                                        t["prediction_id"] == ref["prediction_id"]
                                        for t in item["sources"][sid]["predicted"]
                                    ),
                                    "TAG_ARTIFACT_INVALID",
                                )
            else:
                confirmed = self.g.compile({**confirmed_f, "assets": assets, "corrections": corrections}, {})[
                    "assets"
                ]
                matched = delta.matching(assets, facts, source_batches) if delta else {}
                by_source = {}
                remaining = CHUNK_OBSERVATION_BUDGET
                for source, sf, refs, assignments in source_batches:
                    guard()
                    sid = source["member"]["source_id"]
                    view = dict(matched.get(sid, {}))
                    reused_pairs += len(view)
                    remaining -= sum(len(value["predicted"]) for value in view.values())
                    require(remaining >= 0, "PROJECTION_BUDGET_EXCEEDED", status=413)
                    changed = [asset for asset in assets if asset["asset_id"] not in view]
                    if changed:
                        changed_ids = [asset["asset_id"] for asset in changed]
                        outputs = self._chunk_outputs(source, refs, changed, packs, manifests)
                        checked_predictions += len(outputs)
                        fresh = self.g.compile(
                            {
                                **sf,
                                "assets": changed,
                                "corrections": [e for aid in changed_ids for e in facts.get(aid, ())],
                                "assignments": [assignments[aid] for aid in changed_ids if aid in assignments],
                            },
                            outputs,
                            projection_budget=remaining,
                        )["assets"]
                        remaining -= sum(len(value["predicted"]) for value in fresh.values())
                        view.update(fresh)
                    by_source[sid] = view
                rows = [
                    dict(
                        asset_id=aid,
                        confirmed=confirmed[aid],
                        sources={sid: view[aid] for sid, view in by_source.items()},
                    )
                    for aid in ids
                ]
                chunk = {"input_hash": input_hash, "index": 0 if stable else index, "rows": rows}
                if stable:
                    chunk["storage"] = "stable-v1"
                # Sealed observations already exist. Keep their final integrity
                # check in verify_chunks, but don't query them under a write lock.
                batches = self.pub.observation_batches(chunk, templates, existing=matched)
                if batched:
                    first = list(islice(batches, 9))
                    if len(first) <= 8:
                        if len(pending_observations) + len(first) > 8:
                            flush(offset)
                        pending_observations.extend(first)
                        batches = iter(())
                    else:
                        flush(offset)
                        batches = chain(first, batches)
                while group := list(islice(batches, 8)):
                    guard()
                    require(
                        shutil.disk_usage(self.store.path.parent).free >= PUBLICATION_DISK_RESERVE,
                        "DISK_FULL",
                        "来源发布所用磁盘的剩余空间低于 8 GiB。",
                        status=409,
                    )
                    with self.store.write() as tx:
                        self.jobs.guard(tx, job["job_id"], job["lease_token"])
                        self.validate_context(tx, f)
                        for batch in group:
                            self.pub.materialize(tx, batch)
            if not resumed:
                if batched:
                    if existing:
                        chunks.append(existing)
                    else:
                        rebuilt_chunks += 1
                        encoded = canonical(chunk)
                        cid = hashlib.sha256(encoded.encode()).hexdigest()
                        chunks.append(cid)
                        pending_chunks.append((cid, encoded))
                    if len(pending_chunks) >= 8 or len(chunks) - persisted >= 64 or index + 1 == len(layout):
                        flush(end)
                else:
                    with self.store.write() as tx:
                        self.jobs.guard(tx, job["job_id"], job["lease_token"])
                        self.validate_context(tx, f)
                        if not existing:
                            rebuilt_chunks += 1
                        chunks.append(existing or self.pub.save_chunk(tx, chunk))
                        checkpoint(tx, end)
            if previous_receipt:
                receipt = previous_receipt
            else:
                tallies = {sid: dict.fromkeys(COVERAGE_STATES, 0) for sid in templates}
                n = n_all = n_any = n_conflicts = 0
                for item in chunk["rows"]:
                    aid = item["asset_id"]
                    if aid not in required:
                        continue
                    n += 1
                    eligible_sources = 0
                    for sid, result in item["sources"].items():
                        assignment = assignments_by_source[sid].get(aid)
                        state = assignment["state"] if assignment else "UNPROCESSED"
                        require(result["ready"] or state != "READY", "TAG_ARTIFACT_INVALID")
                        tallies[sid]["READY" if result["ready"] else state] += 1
                        eligible_sources += result["ready"]
                    n_all += bool(counts and eligible_sources == len(counts))
                    n_any += bool(eligible_sources)
                    n_conflicts += bool(
                        any(result["conflict_raw"] for result in item["sources"].values())
                        or (rules and self.pub.conflicting_concepts(item["sources"], rules))
                    )
                receipt = dict(input_hash=input_hash, first=ids[0], last=ids[-1], count=n,
                               all_ready=n_all, any_ready=n_any, conflicts=n_conflicts, sources=tallies)
            if retain_receipts:
                receipts[chunks[index]] = receipt
            seen += receipt["count"]
            all_ready += receipt["all_ready"]
            any_ready += receipt["any_ready"]
            conflict_count += receipt["conflicts"]
            for sid, result in receipt["sources"].items():
                for state, value in result.items():
                    counts[sid][state] += value
        require(seen == len(required), "TAG_ARTIFACT_INVALID")
        coverage = dict(
            total_assets=seen,
            total_pairs=seen * len(counts),
            ready_pairs=sum(source["READY"] for source in counts.values()),
            all_sources_ready=all_ready,
            any_source_ready=any_ready,
            sources=list(counts.values()),
            conflict_count=conflict_count,
            cross_source_rules_configured=bool(rules),
        )
        implicit = f.get("implicit_unprocessed", 0)
        if implicit:
            coverage["total_assets"] += implicit
            coverage["total_pairs"] += implicit * len(coverage["sources"])
            for counts in coverage["sources"]:
                counts["UNPROCESSED"] += implicit
        require(
            f["confirm_partial"] or coverage["ready_pairs"] == coverage["total_pairs"],
            "PREDICTION_COVERAGE_INCOMPLETE",
        )
        return dict(
            format_version=3,
            source_set_id=f["source_set_id"],
            members=f["members"],
            source_headers=templates,
            confirmed_header=confirmed_header,
            chunks=chunks,
            **({"chunk_storage": "stable-v1"} if stable else {}),
            **({"reuse_directory": receipts} if retain_receipts else {}),
            asset_count=len(f["assets"]),
            input_hash=row["checksum"],
            coverage=coverage,
            source_registry_revision=f["source_registry_revision"],
            previous_source_set_id=f["previous_source_set_id"],
        )

    @staticmethod
    def _check_commit_headroom():
        remaining = commit_headroom()
        require(
            remaining is None or remaining >= PUBLICATION_COMMIT_RESERVE,
            "SOURCE_PUBLICATION_CAPACITY_EXCEEDED",
            "当前系统提交内存不足以继续发布，可在余量恢复后重试。",
            status=409,
        )

    def _stage_search_postings(self, tx, frozen, data, verified, guard):
        count = data["asset_count"]
        if data.get("reuse_directory") or count < MIN_PERSISTED_POSTINGS_ASSETS:
            return verified
        budget = count * 4096
        root = self.vision.root / POSTINGS_ROOT
        commit_remaining = commit_headroom()
        if (psutil.virtual_memory().available < budget + 4 * 1024**3
                or (commit_remaining is not None and commit_remaining < budget + PUBLICATION_COMMIT_RESERVE)
                or shutil.disk_usage(self.vision.root).free < budget + PUBLICATION_DISK_RESERVE):
            return verified
        require(not has_link(root), "TAG_ARTIFACT_INVALID")
        root.mkdir(parents=True, exist_ok=True)
        version = uid()
        with directory_guard(root), tempfile.TemporaryDirectory(prefix="source-postings-", dir=root) as work:
            artifact = Path(work) / "postings.sqlite3"
            view = self.pub.posting_index_input(tx, frozen, data, version, guard)
            write_postings(artifact, version, PublishedMasks(view))
            with artifact.open("r+b") as stream:
                os.fsync(stream.fileno())
                digest = file_digest(stream, "sha256").hexdigest()
            artifact.replace(root / f"{version}.sqlite3")
        return replace(verified, projection_id=version, postings={"sha256": digest})

    def run(self, job, stopping):
        jid, token = (job["job_id"], job["lease_token"])
        bid = job["payload"]["build_id"]

        def guard():
            self._check_commit_headroom()
            with self.store.read() as tx:
                state = self.jobs.guard(tx, jid, token)
                self.tags.available()
                self.validate_context(tx, f)
                require(not stopping.is_set() and (not state["cancel_requested"]), "TASK_CANCELLED")

        try:
            with self.store.read() as tx:
                row = self.pub.build(tx, bid)
                require(row["job_id"] == jid, "LEASE_LOST")
                self._check_commit_headroom()
                f = self.pub.frozen_input(tx, row)
                if job["payload"].get("purpose") == AUTO_PUBLICATION:
                    # Includes queued builds written by earlier installations.
                    require(authorized_sources(self, tx, f) == f["sources"], "PUBLICATION_REVIEW_REQUIRED")
            if "manual_review" in f or job["payload"].get("purpose") == "manual_tag_review":
                require(job["payload"].get("purpose") == "manual_tag_review"
                        and job["payload"].get("payload_version") == 2
                        and job["payload"].get("review_token") == f.get("manual_review", {}).get("token")
                        and bool(job["payload"].get("review_token")), "PUBLICATION_REVIEW_REQUIRED")
            require(f["build_version"] in {BUILD, INIT_VERSION}, "HANDLER_UNAVAILABLE")
            guard()
            automatic = job["payload"].get("purpose") == AUTO_PUBLICATION
            incremental = automatic or "manual_review" in f
            reuse = {"chunks": set(), "spans": {}, "dependencies": set()} if incremental else None
            data = (self.compute(job, f, row, guard, reuse=reuse) if incremental
                    else self.compute(job, f, row, guard))
            with self.store.write() as tx:
                state = self.jobs.guard(tx, jid, token)
                self.jobs.checkpoint(tx, jid, token, {
                    **state["checkpoint"], "processed": len(f["assets"]),
                    "total": len(f["assets"]), "stage": "VERIFY_INDEX",
                })
            with self.store.read() as tx:
                if incremental:
                    verified = self.pub.verify_chunks(
                        tx, f, data, guard, bid, reused=reuse["chunks"] | reuse["dependencies"],
                        reuse_integrity=reuse["integrity"],
                        certified_spans=reuse["spans"],
                    )
                else:
                    verified = self.pub.verify_chunks(tx, f, data, guard, bid)
                verified = self._stage_search_postings(tx, f, data, verified, guard)
            self._check_commit_headroom()
            with self.store.write() as tx:
                state = self.jobs.guard(tx, jid, token)
                self.tags.available()
                require(not stopping.is_set() and (not state["cancel_requested"]), "TASK_CANCELLED")
                version, revision = self.pub.commit(tx, f, data, bid, jid, verified)
                if job["payload"].get("purpose") == AUTO_PUBLICATION:
                    acknowledge(tx, f)
                self.jobs.checkpoint(
                    tx,
                    jid,
                    token,
                    {
                        "projection_id": version,
                        "source_set_id": f["source_set_id"],
                        "activation_revision": revision,
                        "processed": len(f["assets"]),
                        "search_updated": True,
                        **({"rebuilt_chunks_this_run": state["checkpoint"].get("rebuilt_chunks_this_run", 0),
                            "chunks": len(data["chunks"]),
                            "certified_reused_chunks": len(reuse["chunks"]),
                            "prediction_artifacts_checked": state["checkpoint"].get("prediction_artifacts_checked", 0),
                            "coverage_assets": data["coverage"]["total_assets"],
                            "directory_reused_chunks": len(reuse["spans"]),
                            "total_chunks": len(data["chunks"]),
                            "reused_source_rows": state["checkpoint"].get("reused_source_rows", 0),
                            **({"index_scope_reason": state["checkpoint"]["index_scope_reason"]}
                               if "index_scope_reason" in state["checkpoint"] else {}),
                            } if incremental else {}),
                    },
                )
                self.jobs.finish(tx, jid, token, "SUCCEEDED")
        except Exception as exc:
            if isinstance(exc, PVIError) and exc.code == "LEASE_LOST":
                raise
            code = exc.code if isinstance(exc, PVIError) else "TASK_FAILED"
            sqlite_error = getattr(getattr(exc, "orig", exc), "sqlite_errorname", None) or ""
            if isinstance(exc, MemoryError) or sqlite_error in {"SQLITE_NOMEM", "SQLITE_IOERR_NOMEM"}:
                code = "SOURCE_PUBLICATION_CAPACITY_EXCEEDED"
            elif sqlite_error == "SQLITE_FULL" or (isinstance(exc, OSError) and exc.errno == errno.ENOSPC):
                code = "DISK_FULL"
            elif sqlite_error.startswith("SQLITE_IOERR"):
                code = "SOURCE_PUBLICATION_IO_ERROR"
            if not isinstance(exc, PVIError):
                origin = extract_tb(exc.__traceback__)[-1]
                logging.getLogger(__name__).warning(
                    "Source build failed (%s at %s:%d, SQLite %s)",
                    type(exc).__name__, Path(origin.filename).name, origin.lineno, sqlite_error or "n/a",
                )
            with self.store.write() as tx:
                state = self.jobs.guard(tx, jid, token)
                if code == "TASK_CANCELLED" and stopping.is_set() and not state["cancel_requested"]:
                    self.jobs.yield_claim(tx, jid, token, expected_kind=KIND)
                    return
                self.pub.update_build(
                    tx,
                    bid,
                    {"state": "SUPERSEDED" if code == "SUPERSEDED" else "FAILED"},
                )
                self.jobs.finish(
                    tx,
                    jid,
                    token,
                    "CANCELLED"
                    if code in {"TASK_CANCELLED", "SUPERSEDED", "CAPABILITY_DISABLED"}
                    else "FAILED",
                    {"code": code, "message": "来源集合构建未完成，旧指针未改变"},
                )

    def retry(self, tx, job):
        self.tags.available()
        row = self.pub.build(tx, job["payload"]["build_id"])
        require(
            row["job_id"] == job["job_id"] and job["state"] in {"FAILED", "CANCELLED"}, "JOB_NOT_RETRYABLE"
        )
        f = self.pub.frozen_input(tx, row)
        require(f["build_version"] != INIT_VERSION, "INIT_REPREPARE_REQUIRED", "请返回相册重新准备", 409)
        require(not f.get("manual_review"), "PUBLICATION_REVIEW_REQUIRED")
        require(not f.get("scope_handoff_id"), "SCOPED_TAG_RETRY_REQUIRED")
        require(
            f["build_version"] == BUILD and job["payload"].get("payload_version") == 1, "HANDLER_UNAVAILABLE"
        )
        self.validate_context(tx, f)
        new = self.jobs.submit_tagging(tx, KIND, job["payload"], job["job_id"])
        self.pub.update_build(
            tx, {"build_id": row["build_id"]}["build_id"], {"job_id": new["job_id"], "state": "QUEUED"}
        )
        return new

    def change_state(self, tx, sid, data):
        self.tags.available()
        source = self.tags.sources.get(tx, sid)
        require(source["revision"] == data["expected_revision"], "SOURCE_STATE_CONFLICT")
        target = data["state"]
        if source["state"] == target:
            return source
        pointer = self.tags.sources.pointer(tx)
        if target == "ARCHIVED":
            require(not any((m["source_id"] == sid for m in pointer["members"])), "SOURCE_IN_USE")
            for row in self.pub.build_records(tx):
                if self.jobs.get(tx, row["job_id"])["state"] in {"QUEUED", "RUNNING"}:
                    require(
                        not any(
                            (
                                m["source_id"] == sid
                                for m in checked(row["input_json"], row["checksum"])["members"]
                            )
                        ),
                        "SOURCE_IN_USE",
                    )
        links = {r["profile_id"] for r in self.tags.sources.profile_links(tx, source_id=sid)}
        for run in self.vision.run_records(tx):
            if run["profile_id"] in links and self.jobs.get(tx, run["job_id"])["state"] in {
                "QUEUED",
                "RUNNING",
            }:
                require(target != "ARCHIVED", "SOURCE_IN_USE")
                if target == "REVOKED":
                    self.jobs.cancel(tx, run["job_id"])
        return self.tags.sources.transition(tx, sid, target, data["expected_revision"])

    def group(self, tx, gid):
        rows = self.pub.group_records(tx, group_id=gid)
        require(rows, "NOT_FOUND", status=404)
        record = rows[0]
        data = checked(record["data_json"], record["checksum"])
        members = [{**m, "job": self.jobs.get(tx, m["job_id"])} for m in data["members"]]
        total = len(data["selection"]["required"])
        for member in members:
            run = self.vision.run_record(tx, member["run_id"])
            if run["job_id"] == member["job_id"]:
                device = self.tagging.summary(tx, PREDICT, run).get("device_execution")
                if device is not None:
                    member["device_execution"] = device
            counts = self.jobs.item_counts(tx, member["job_id"])
            succeeded, failed = counts.get("SUCCEEDED", 0), counts.get("FAILED", 0)
            require(succeeded + failed <= total, "TAG_ARTIFACT_INVALID")
            member["progress"] = dict(
                total_pairs=total,
                succeeded_pairs=succeeded,
                failed_pairs=failed,
                pending_pairs=total - succeeded - failed,
            )
        progress = {
            key: sum(m["progress"][key] for m in members)
            for key in ("total_pairs", "succeeded_pairs", "failed_pairs", "pending_pairs")
        }
        states = [m["job"]["state"] for m in members]
        if any((s in {"QUEUED", "RUNNING"} for s in states)):
            state = "QUEUED" if all((s == "QUEUED" for s in states)) else "RUNNING"
        elif all((s == "SUCCEEDED" for s in states)):
            state = "SUCCEEDED"
        elif any((s in {"SUCCEEDED", "PARTIAL"} for s in states)):
            state = "PARTIAL"
        elif "FAILED" in states:
            state = "FAILED"
        else:
            state = "CANCELLED"
        return {
            "group_id": gid,
            "previous_group_id": record["previous_group_id"],
            "source_set_id": data["source_set_id"],
            "state": state,
            "members": members,
            "progress": progress,
            "input": data,
        }

    def save_group(self, tx, sid, selection, members, context, previous=None):
        gid = uid()
        data = dict(source_set_id=sid, selection=selection, members=members, publication_context=context)
        self.pub.add_group(
            tx,
            dict(
                group_id=gid,
                previous_group_id=previous,
                data_json=canonical(data),
                checksum=checksum(data),
                created_at=now(),
            ),
        )
        return self.group(tx, gid)

    def create_group(self, tx, sid, data):
        self.tagging.available(True)
        sel = self.selection(data["selection_id"])
        require(
            sel["action"] == "SOURCE_SET"
            and sel["source_set_id"] == sid
            and (sel["catalog_revision"] == self.store.revision(tx)),
            "SELECTION_STALE",
        )
        definition = self.tags.sources.definition(tx, sid)
        self.create(tx, definition, False)
        pointer = self.tags.sources.pointer(tx)
        context = (
            {"source_set_id": sid, "activation_revision": pointer["activation_revision"]}
            if pointer["source_set_id"] == sid
            else None
        )
        if context:
            try:
                self.g.projection(tx, paged=True)
            except PVIError:
                context = None
        members = []
        for member in definition["members"]:
            frozen = {
                "purpose": "PREDICT",
                "profile_id": member["profile_id"],
                "catalog_revision": sel["catalog_revision"],
                "assets": sel["required"],
                "include_hidden": sel["include_hidden"],
                "library_ids": sel["library_ids"],
            }
            result = self.tagging.queue_frozen_selection(
                tx,
                PREDICT,
                {"profile_id": member["profile_id"], "expected_catalog_revision": sel["catalog_revision"]},
                frozen,
                context,
                True,
            )
            members.append({**member, "run_id": result["run_id"], "job_id": result["job_id"]})
        return self.save_group(tx, sid, sel, members, context)

    def create_scoped_group(self, tx, hid, context, assets, *, library_ids=None, followup_admissions=None):
        from pvi_core.kernel.ingest_handoff import requested_members
        from pvi_core.workflows.tagging import active_prediction_assets

        self.tagging.available(True)
        self.create(tx, self.tags.sources.definition(tx, context["source_set_id"]), False)
        revision = self.store.revision(tx)
        selection = dict(required=assets, include_hidden=False, library_ids=library_ids or [])
        if hid:
            selection["scope_handoff_id"] = hid
        publication = {
            "source_set_id": context["source_set_id"],
            "activation_revision": context["activation_revision"],
        }
        members = []
        for m in requested_members(context):
            selected = assets
            if followup_admissions is not None:
                if m["source_id"] not in followup_admissions:
                    continue
                digests = {a["asset_id"]: a["sha256"] for a in assets}
                ready = tx.connection.exec_driver_sql(
                    """SELECT a.asset_id,t.asset_sha256 FROM tag_prediction_assignments a
                       JOIN tag_prediction_artifacts t ON t.prediction_id=a.prediction_id
                       WHERE a.profile_id=? AND a.state='READY' AND t.fingerprint=?
                         AND a.asset_id IN (SELECT value FROM json_each(?))""",
                    (m["profile_id"], m["fingerprint"], json.dumps(list(digests))),
                )
                covered = {aid for aid, sha in ready if digests[aid] == sha}
                busy = active_prediction_assets(tx, m["profile_id"], digests)
                selected = [a for a in assets if a["asset_id"] not in covered and a["asset_id"] not in busy]
                if not selected:
                    continue
            frozen = dict(
                purpose="PREDICT",
                profile_id=m["profile_id"],
                catalog_revision=revision,
                assets=selected,
                include_hidden=False,
                library_ids=selection["library_ids"],
                scope_handoff_id=hid,
            )
            if hid is None and library_ids:
                # This marker is also present in 0.2.11 automatic folder batches.
                frozen["publish_after_batch"] = True
            run = self.tagging.queue_frozen_selection(
                tx,
                PREDICT,
                {"profile_id": m["profile_id"], "expected_catalog_revision": revision},
                frozen,
                publication,
                True,
                admission=followup_admissions[m["source_id"]] if followup_admissions is not None else None,
            )
            members.append(
                {
                    "source_id": m["source_id"],
                    "profile_id": m["profile_id"],
                    "run_id": run["run_id"],
                    "job_id": run["job_id"],
                }
            )
        if followup_admissions is not None and not members:
            return None
        return self.save_group(tx, context["source_set_id"], selection, members, publication)

    def cancel_group(self, tx, gid):
        self.tags.available()
        group = self.group(tx, gid)
        for member in group["members"]:
            self.jobs.cancel(tx, member["job_id"])
        return self.group(tx, gid)

    def retry_group(self, tx, gid, allow_scope=False):
        self.tagging.available(True)
        group = self.group(tx, gid)
        require(
            allow_scope or not group["input"]["selection"].get("scope_handoff_id"),
            "SCOPED_TAG_RETRY_REQUIRED",
        )
        require(group["state"] in {"FAILED", "PARTIAL", "CANCELLED"}, "JOB_NOT_RETRYABLE")
        self.create(tx, self.tags.sources.definition(tx, group["source_set_id"]), False)
        members = []
        for m in group["members"]:
            require(m["job"]["state"] not in {"QUEUED", "RUNNING"}, "PREDICTION_BUSY")
            if m["job"]["state"] == "SUCCEEDED":
                jid = m["job_id"]
            else:
                jid = self.tagging.retry(tx, m["job"], allow_scope=allow_scope)["job_id"]
            members.append({k: m[k] for k in ("source_id", "profile_id", "run_id")} | {"job_id": jid})
        data = group["input"]
        return self.save_group(
            tx, group["source_set_id"], data["selection"], members, data["publication_context"], gid
        )

    def incremental(self, job, pid, stopping):
        try:
            return self._incremental(job, pid, stopping)
        except PVIError as exc:
            if exc.code not in {
                "SUPERSEDED",
                "SELECTION_STALE",
                "SOURCE_SCOPE_UNAVAILABLE",
                "SOURCE_SET_CONFLICT",
            }:
                raise
            with self.store.write() as tx:
                state = self.jobs.guard(tx, job["job_id"], job["lease_token"])
                for row in self.pub.build_records(tx, job_id=job["job_id"]):
                    if row["state"] == "RUNNING":
                        self.pub.update_build(
                            tx, {"build_id": row["build_id"]}["build_id"], {"state": "SUPERSEDED"}
                        )
                self.jobs.checkpoint(
                    tx,
                    job["job_id"],
                    job["lease_token"],
                    {**state["checkpoint"], "publication": {"state": "BLOCKED", "reason_code": exc.code}},
                )
            return False

    def _incremental(self, job, pid, stopping):
        with self.store.read() as tx:
            run = self.vision.run_record(tx, job["payload"]["run_id"])
            data = checked(run["manifest_json"], run["checksum"])
            pointer = self.tags.sources.pointer(tx)
            context = data.get("publication_context")
            if (
                not context
                or data.get("source_registry_revision") != self.store.revision(tx, "source_registry")
                or context
                != {
                    "source_set_id": pointer["source_set_id"],
                    "activation_revision": pointer["activation_revision"],
                }
                or (not any((m["profile_id"] == pid for m in pointer["members"])))
            ):
                return False
            header = (
                self.pub.projection_header(tx, pointer["projection_id"]) if pointer["projection_id"] else None
            )
            if (
                header
                and header["prediction_revision"] == self.store.revision(tx, "prediction")
                and header["taxonomy_revision"] == self.store.revision(tx, "taxonomy")
            ):
                self.tags.available()
                return False
            f = self.freeze(tx, pointer["source_set_id"], automatic=True,
                            publication_runs={run["run_id"]: data.get("scope_handoff_id")})
        bid = uid()
        payload, digest, pages, artifact = prepare_input(self.vision.root, f)
        with self.store.write() as tx:
            self.jobs.guard(tx, job["job_id"], job["lease_token"])
            self.validate_context(tx, f)
            row = dict(
                build_id=bid,
                job_id=job["job_id"],
                input_json=payload,
                checksum=digest,
                chunks_json="[]",
                state="RUNNING",
                projection_id=None,
                created_at=now(),
                input_artifact=artifact,
            )
            self.pub.add_build(tx, row, pages)

        def guard():
            self._check_commit_headroom()
            with self.store.read() as tx:
                current = self.jobs.guard(tx, job["job_id"], job["lease_token"])
                self.tags.available()
                self.validate_context(tx, f)
                require(not stopping.is_set() and (not current["cancel_requested"]), "TASK_CANCELLED")

        computed = self.compute(job, f, row, guard)
        with self.store.read() as tx:
            verified = self.pub.verify_chunks(tx, f, computed, guard, bid)
            verified = self._stage_search_postings(tx, f, computed, verified, guard)
        self._check_commit_headroom()
        with self.store.write() as tx:
            current = self.jobs.guard(tx, job["job_id"], job["lease_token"])
            require(not stopping.is_set() and (not current["cancel_requested"]), "TASK_CANCELLED")
            version, revision = self.pub.commit(tx, f, computed, bid, job["job_id"], verified)
            self.jobs.checkpoint(
                tx,
                job["job_id"],
                job["lease_token"],
                {
                    **current["checkpoint"],
                    "projection_id": version,
                    "source_set_id": f["source_set_id"],
                    "search_updated": True,
                },
            )
        return True

    def settings(self, tx, data):
        if data["auto_process_new"] and getattr(self, "scope_guard", None):
            self.scope_guard(tx)
        self.tags.available()
        pointer = self.tags.sources.pointer(tx)
        require(pointer["source_set_id"] == data.get("expected_active_source_set_id"), "SOURCE_SET_CONFLICT")
        current = self.g.settings(tx)
        require(current["revision"] == data["expected_revision"], "SETTINGS_REVISION_CONFLICT")
        if data["auto_process_new"]:
            self.tagging.available(True)
            require(pointer["source_set_id"], "SOURCE_SET_NOT_ACTIVE", status=503)
            self.create(tx, self.tags.sources.definition(tx, pointer["source_set_id"]), False)
            self.g.projection(tx, paged=True)
            for member in pointer["members"]:
                profile = self.tags.profile(tx, member["profile_id"])
                self.tagging.check_admission(self.vision.manifest(tx, profile["fingerprint"]))
        scope = data["library_scope"]
        for lid in scope["ids"]:
            self.assets.library(tx, lid)
        baseline = (
            self.g.auto_baseline(tx)
            if current["auto_process_new"] and data["auto_process_new"]
            else {a["asset_id"] for a in self.assets.tag_snapshot(tx)}
        )
        return self.g.set_source_settings(tx, data, baseline)

    def reconcile(self):
        if not self.tags.enabled or not self.tagging.enabled:
            return
        with self.store.read() as tx:
            setting = self.g.settings(tx)
            if setting["auto_process_new"] and getattr(self, "scope_guard", None):
                self.scope_guard(tx)
            pointer = self.tags.sources.pointer(tx)
            if (
                not setting["auto_process_new"]
                or not pointer["source_set_id"]
                or setting.get("expected_active_source_set_id") != pointer["source_set_id"]
            ):
                return
            self.g.projection(tx, paged=True)
            baseline = self.g.auto_baseline(tx)
            scope = setting["library_scope"]
            libs = scope["ids"] if scope["mode"] == "FIXED_IDS" else []
            if scope["mode"] == "FIXED_IDS":
                enabled = {r["library_id"] for r in self.assets.libraries(tx) if r["enabled"]}
                libs = [i for i in libs if i in enabled]
                if not libs:
                    return
            ids = []
            cursor = None
            while True:
                page = self.assets.list_assets(tx, libs, False, "imported_asc", cursor, 200)
                ids.extend(a["asset_id"] for a in page["items"] if a["asset_id"] not in baseline)
                require(len(ids) <= 100000, "SELECTION_TOO_LARGE", status=413)
                cursor = page["next_cursor"]
                if not cursor:
                    break
            info = self.assets.annotation_availability(tx, ids)
            pending = []
            runs = self.vision.run_records(tx)
            for member in pointer["members"]:
                require(
                    self.tags.sources.get(tx, member["source_id"])["state"] == "AVAILABLE",
                    "SOURCE_SCOPE_UNAVAILABLE",
                )
                existing = {r["asset_id"] for r in self.tags.assignment_records(tx, member["profile_id"])}
                for run in runs:
                    if run["profile_id"] == member["profile_id"]:
                        existing.update(
                            a["asset_id"] for a in checked(run["manifest_json"], run["checksum"])["assets"]
                        )
                selected = [
                    {"asset_id": i, "sha256": info[i]["sha256"]}
                    for i in ids
                    if i not in existing and info[i]["readable"] and not info[i]["hidden"]
                ]
                if selected:
                    pending.append((member["profile_id"], selected))
            catalog = self.store.revision(tx)
            registry = self.store.revision(tx, "source_registry")
            revision = setting["revision"]
            context = {
                "source_set_id": pointer["source_set_id"],
                "activation_revision": pointer["activation_revision"],
            }
        if not pending:
            return
        with self.store.write() as tx:
            current = self.g.settings(tx)
            pointer = self.tags.sources.pointer(tx)
            if (
                current["revision"] != revision
                or not current["auto_process_new"]
                or self.store.revision(tx) != catalog
                or self.store.revision(tx, "source_registry") != registry
                or context
                != {
                    "source_set_id": pointer["source_set_id"],
                    "activation_revision": pointer["activation_revision"],
                }
            ):
                return
            for pid, selected in pending:
                frozen = dict(
                    purpose="PREDICT",
                    profile_id=pid,
                    catalog_revision=catalog,
                    assets=selected,
                    include_hidden=False,
                    library_ids=libs,
                )
                self.tagging.queue_frozen_selection(
                    tx,
                    PREDICT,
                    {"profile_id": pid, "expected_catalog_revision": catalog},
                    frozen,
                    context,
                    True,
                )

    def gc_chunks(self, tx, apply=False):
        return self.pub.gc(tx, apply)
