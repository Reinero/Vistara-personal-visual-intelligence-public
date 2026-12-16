"""M2-A cross-owner orchestration; drafts store results without activating search."""

import errno
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from collections import Counter
from traceback import extract_tb

from sqlalchemy import text

from pvi_core.assets.raster import verified_prediction_digest
from pvi_core.kernel import pixai_compat
from pvi_core.kernel.execution_recipes import CPU_FALLBACK_MAX_IMAGES, FALLBACK_ERRORS, validate_device_state
from pvi_core.kernel.tag_types import canonical, checked, checksum, require
from pvi_core.kernel.types import PVIError, now, uid
from pvi_core.workflows.cancelled_tag_runs import RECOVERY_KEY
from pvi_core.workflows.tag_publication_pending import record_pending

PREDICT = "workflows.tags.predict"
IMPORT = "workflows.tags.legacy_import"
BUILD = "tagging-a-v1"
COLLECTION_RESET_PREFIX = "tag-cleanup:"


def active_prediction_assets(tx, profile_id, selected, exclude_run=None):
    """Check overlapping assets without fetching completed manifests or job checkpoints."""
    active = set()
    for run_id, raw, digest in tx.connection.exec_driver_sql(
        """SELECT r.run_id,r.manifest_json,r.checksum
           FROM jobs j CROSS JOIN tag_prediction_runs r USING(job_id)
           WHERE j.state IN ('QUEUED','RUNNING') AND r.profile_id=?""",
        (profile_id,),
    ):
        if run_id != exclude_run:
            active.update(a["asset_id"] for a in checked(raw, digest)["assets"] if a["asset_id"] in selected)
    return active


class PredictionYielded(Exception):
    """The process released its lease for a serial CPU continuation."""


class TaggingWorkflows:
    def __init__(
        self,
        store,
        assets,
        jobs,
        vision,
        taxonomy,
        data_dir,
        enabled,
        factory,
        runtime_available=True,
        runtime_check=None,
        device_check=None,
    ):
        self.store, self.assets, self.jobs, self.vision, self.taxonomy = store, assets, jobs, vision, taxonomy
        self.root, self.enabled, self.factory = data_dir, enabled, factory
        self.secret = secrets.token_bytes(32)
        self.runtime_available = runtime_available
        self.runtime_check = runtime_check
        self.device_check = device_check
        self.live_gpu_budget = None
        self.on_publish = None
        self.model_processes = None

    def _isolate_model(self, manifest):
        # Older process providers implement plan/run for every model.
        applies = getattr(self.model_processes, "applies", None)
        return applies is None or applies(manifest)

    def run_isolated(self, job, stopping):
        with self.store.read() as tx:
            record = self.vision.run_record(tx, job["payload"]["run_id"])
            frozen = checked(record["manifest_json"], record["checksum"])
            manifest = self.vision.manifest(tx, frozen["fingerprint"])
            if frozen["fingerprint"] == pixai_compat.SOURCE and frozen.get("device_execution"):
                state = self.vision.device_state(tx, record["run_id"])
                validate_device_state(frozen, state)
                if state["active_recipe_id"] in pixai_compat.BRIDGED:
                    manifest = self.vision.manifest(tx, pixai_compat.RUNTIME)
                    require(self.model_processes.uses_managed_pixai(manifest), "MODEL_RUNTIME_MISMATCH")
            isolate = self._isolate_model(manifest)
            wd_overlay = False
            if isolate and manifest["adapter_id"] == "onnx-tagger-v1" and frozen.get("device_execution"):
                state = self.vision.device_state(tx, record["run_id"])
                validate_device_state(frozen, state)
                recipe = self.vision.execution_recipe(tx, state["active_recipe_id"], frozen["fingerprint"])
                wd_overlay = recipe["runtime_parameters"]["ort_distribution"] == "onnxruntime-gpu"
        if not isolate:
            return self.run(job, stopping)
        from pvi_core.vision.model_process import transient_model_error

        try:
            exited = self.model_processes.run(manifest, job, stopping, wd_overlay=wd_overlay)
        except PVIError as exc:
            with self.store.write() as tx:
                current = self.jobs.guard(tx, job["job_id"], job["lease_token"])
                cp = current["checkpoint"]
                if current["cancel_requested"] or stopping.is_set():
                    self.jobs.yield_claim(tx, job["job_id"], job["lease_token"])
                    return
                if transient_model_error(exc) and not cp.get("process_retry"):
                    self.jobs.checkpoint(tx, job["job_id"], job["lease_token"], cp | {
                        "process_retry": 1, "process_retry_reason": exc.details.get("reason_code", exc.code),
                    })
                    self.jobs.yield_claim(tx, job["job_id"], job["lease_token"])
                    return
            raise
        if exited:
            try:
                with self.store.read() as tx:
                    self.jobs.guard(tx, job["job_id"], job["lease_token"])
            except PVIError as exc:
                if exc.code == "LEASE_LOST":
                    return  # The model child committed its terminal state.
                raise
            raise PVIError(
                "MODEL_PROCESS_EXITED", "Model process exited without recording a terminal state", 503
            )
        else:
            # Forced shutdown before the child's next checkpoint. The process
            # has already exited, so it cannot commit another result.
            try:
                with self.store.write() as tx:
                    if job.get("parallel_people") or job.get("resume_on_stop"):
                        self.jobs.yield_claim(tx, job["job_id"], job["lease_token"])
                    else:
                        self.jobs.finish(
                            tx,
                            job["job_id"],
                            job["lease_token"],
                            "CANCELLED",
                            {"code": "TASK_CANCELLED", "message": "Service stopped during prediction"},
                        )
            except PVIError as exc:
                if exc.code != "LEASE_LOST":
                    raise

    def available(self, predict=False):
        self.taxonomy.available()
        if predict:
            require(self.enabled, "CAPABILITY_DISABLED", "自动预测模块未启用", 503)
            require(self.runtime_available, "PREDICTOR_UNAVAILABLE", "尚未安装tagger运行依赖", 503)

    def owner(self, kind):
        return self.vision if kind == PREDICT else self.taxonomy

    def check_admission(self, manifest, *, stopping=None):
        if self.runtime_check:
            self.runtime_check(manifest)
        if stopping is not None and self.model_processes is not None and self._isolate_model(manifest):
            from pvi_core.vision.model_process import ModelProcesses, transient_model_error

            started = time.perf_counter()
            for attempt in (1, 2):
                try:
                    ModelProcesses.guard_plan_stop(stopping)
                    decision = self.model_processes.plan(manifest, stopping=stopping)
                    return decision | {"probe_attempts": attempt, "probe_ms": round(
                        (time.perf_counter() - started) * 1000, 2
                    )}
                except PVIError as exc:
                    if attempt == 2 or not transient_model_error(exc):
                        raise PVIError(exc.code, exc.message, exc.status, **(exc.details | {
                            "probe_attempts": attempt, "probe_ms": round((time.perf_counter() - started) * 1000, 2),
                        })) from exc
                    stopping.wait(0.25)
        return self.device_check(manifest) if self.device_check else None

    def preview(self, data):
        purpose = data.get("purpose") or ("PREDICT" if data.get("profile_id") else "IMPORT")
        require((purpose == "IMPORT") == (data.get("profile_id") is None), "VALIDATION_ERROR", status=422)
        self.available(purpose == "PREDICT")
        with self.store.read() as tx:
            if data.get("profile_id"):
                profile = self.taxonomy.profile(tx, data["profile_id"])
                self.check_admission(self.vision.manifest(tx, profile["fingerprint"]))
            revision = self.store.revision(tx)
            ids = data.get("asset_ids")
            if ids is None:
                scope = data["library_scope"]
                libs = scope["ids"] if scope["mode"] == "FIXED_IDS" else []
                ids = []
                cursor = None
                while True:
                    page = self.assets.list_assets(
                        tx, libs, data["include_hidden"], "imported_asc", cursor, 200
                    )
                    ids.extend(a["asset_id"] for a in page["items"])
                    require(len(ids) <= 100000, "SELECTION_TOO_LARGE", status=413)
                    cursor = page["next_cursor"]
                    if not cursor:
                        break
            info = self.assets.annotation_availability(tx, ids)
            require(all(a in info for a in ids), "NOT_FOUND", status=404)
            pool = [
                {"asset_id": a, "sha256": info[a]["sha256"]}
                for a in sorted(set(ids))
                if info[a]["readable"] and (data["include_hidden"] or not info[a]["hidden"])
            ]
        require(pool, "SELECTION_EMPTY", "没有可处理的图片", 422)
        selection = {
            "format_version": 1,
            "catalog_revision": revision,
            "profile_id": data.get("profile_id"),
            "purpose": purpose,
            "include_hidden": data["include_hidden"],
            "library_ids": data["library_scope"]["ids"] if data.get("library_scope") else [],
            "assets": pool,
            "expires_at": time.time() + 3600,
        }
        identity = uid()
        folder = self.root / "staging" / "tag-selections"
        folder.mkdir(parents=True, exist_ok=True)
        files = sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime)
        for p in files[:-99]:
            p.unlink(missing_ok=True)
        (folder / (identity + ".json")).write_text(canonical(selection), encoding="utf-8")
        signature = hmac.new(
            self.secret, (identity + checksum(selection)).encode(), hashlib.sha256
        ).hexdigest()
        with self.store.read() as tx:
            if data.get("profile_id"):
                profile = self.taxonomy.profile(tx, data["profile_id"])
                dimension = self.vision.manifest(tx, profile["fingerprint"])["output_dimension"]
                estimated = len(pool) * (dimension * 24 + 512)
            else:
                estimated = len(pool) * 6 * 1024 * 1024
        return {
            "estimated_output_bytes": estimated,
            "estimate_basis": "upper_bound_without_cache_reuse",
            "excluded_by_reason": {
                "unavailable": sum(not v["readable"] for v in info.values()),
                "hidden": sum(
                    v["readable"] and v["hidden"] and not data["include_hidden"] for v in info.values()
                ),
            },
            "selection_id": identity + "." + signature,
            "checksum": checksum(selection),
            "catalog_revision": revision,
            "count": len(pool),
            "excluded_count": len(set(ids)) - len(pool),
            "expires_at": selection["expires_at"],
        }

    def selection(self, token):
        try:
            identity, signature = token.split(".")
            from uuid import UUID

            UUID(identity)
            data = json.loads(
                (self.root / "staging" / "tag-selections" / (identity + ".json")).read_text(encoding="utf-8")
            )
            expected = hmac.new(self.secret, (identity + checksum(data)).encode(), hashlib.sha256).hexdigest()
            require(
                hmac.compare_digest(expected, signature) and data["expires_at"] > time.time(),
                "SELECTION_STALE",
            )
            return data
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise PVIError("SELECTION_STALE", "预览已过期，请重新预览", 409) from e

    def queue(self, tx, kind, data):
        self.available(kind == PREDICT)
        frozen = self.selection(data["selection_id"])
        return self.queue_frozen_selection(tx, kind, data, frozen)

    def queue_frozen_selection(
        self, tx, kind, data, frozen, publication_context=None, source_group=False, *, admission=None
    ):
        self.available(kind == PREDICT)
        require(frozen["catalog_revision"] == self.store.revision(tx), "SELECTION_STALE")
        require(frozen["purpose"] == ("PREDICT" if kind == PREDICT else "IMPORT"), "SELECTION_STALE")
        device_plan = None
        if kind == PREDICT:
            require(
                data["expected_catalog_revision"] == frozen["catalog_revision"]
                and data["profile_id"] == frozen["profile_id"],
                "SELECTION_STALE",
            )
            profile = self.taxonomy.profile(tx, data["profile_id"])
            require(
                self.taxonomy.sources.get(tx, profile["model_source_id"])["state"] == "AVAILABLE",
                "SOURCE_SCOPE_UNAVAILABLE",
            )
            manifest = self.vision.manifest(tx, profile["fingerprint"])
            if admission is None:
                device_plan = self.check_admission(manifest)
            else:
                require(admission[0] == profile["fingerprint"], "SOURCE_CONTEXT_STALE")
                device_plan = admission[1]
            # Runtime hashes are also checked by the worker before use; queueing never runs a model.
            fingerprint = profile["fingerprint"]
        else:
            require(frozen["profile_id"] is None, "SELECTION_STALE")
            profile = None
            manifest = None
            fingerprint = None
        inputs = {
            "assets": frozen["assets"],
            "profile_id": profile["profile_id"] if profile else None,
            "fingerprint": fingerprint,
            "label_manifest_hash": manifest["labels"]["sha256"] if manifest else None,
            "formats": sorted(data.get("formats", [])),
            "include_hidden": frozen["include_hidden"],
            "library_ids": frozen["library_ids"],
            "build_id": BUILD,
            "import_preview": checksum(frozen) if kind == IMPORT else None,
        }
        if source_group:
            inputs.update(
                format_version=2,
                publication_context=publication_context,
                source_registry_revision=self.store.revision(tx, "source_registry"),
            )
            if frozen.get("publish_after_batch"):
                inputs["publish_after_batch"] = True
        if frozen.get("scope_handoff_id"):
            inputs["scope_handoff_id"] = frozen["scope_handoff_id"]
        if kind == PREDICT:
            if data.get("cache_only"):
                inputs["cache_only"] = True
            # A cleanup invalidates the earlier completed run receipt, even when the
            # exact same assets, model and recipe are selected a second time.
            ids = json.dumps([asset["asset_id"] for asset in inputs["assets"]])
            resets = tx.connection.execute(text("""
                SELECT name,value FROM app_state
                WHERE name IN (SELECT :prefix||value FROM json_each(:ids)) ORDER BY name
            """), {"prefix": COLLECTION_RESET_PREFIX, "ids": ids}).all()
            if resets:
                inputs["collection_cleanup_stamp"] = checksum([list(row) for row in resets])
        if device_plan and "recipes" in device_plan:
            if device_plan["policy"] == "AUTO" and device_plan["selected_device"] == "cpu":
                require(
                    len(inputs["assets"]) <= CPU_FALLBACK_MAX_IMAGES, "MODEL_CPU_FALLBACK_LIMIT", status=422
                )
            recipes = {
                device: self.vision.register_execution_recipe(tx, recipe, fingerprint)
                for device, recipe in device_plan["recipes"].items()
            }
            inputs["device_execution"] = {
                "policy": device_plan["policy"],
                "recipes": recipes,
                "initial_device": device_plan["selected_device"],
                "initial_reason": device_plan["reason_code"],
            }
        if "manual_missing" in frozen:
            from pvi_core.workflows.manual_tag_prediction import recipe_target

            manual = frozen["manual_missing"]
            require(
                not source_group and kind == PREDICT
                and recipe_target(device_plan, fingerprint) == manual["target"],
                "MODEL_EXECUTION_RECIPE_REQUIRED",
            )
            inputs.update(manual_missing=manual, format_version=3)
        digest = checksum(inputs)
        owner = self.owner(kind)
        old = owner.find_run(tx, digest)
        if old:
            require("manual_missing" not in inputs, "MANUAL_RUN_EXISTS")
            return self.summary(tx, kind, old)
        rid = uid()
        job = self.jobs.submit_tagging(
            tx, kind, {"run_id": rid, "payload_version": inputs.get("format_version", 1)}
        )
        row = {
            "run_id": rid,
            "job_id": job["job_id"],
            "profile_id": inputs["profile_id"],
            "manifest_json": canonical(inputs),
            "checksum": digest,
            "input_hash": digest,
            "created_at": now(),
        }
        if profile:
            self.check_overlap(tx, inputs)
        owner.create_run(tx, row)
        if "device_execution" in inputs:
            self.vision.create_device_state(
                tx, rid, fingerprint, recipes[device_plan["selected_device"]], device_plan["reason_code"]
            )
        if profile:
            for asset in inputs["assets"]:
                current = self.taxonomy.assignment_view(tx, profile["profile_id"], asset["asset_id"])
                if not current or current[0]["state"] != "READY":
                    self.taxonomy.assignment(tx, profile["profile_id"], asset["asset_id"], "PENDING")
        self.store.audit(tx, "tags.run.queue", rid, {"kind": kind, "count": len(inputs["assets"])})
        return self.summary(tx, kind, row)

    def summary(self, tx, kind, row):
        job = self.jobs.get(tx, row["job_id"])
        data = checked(row["manifest_json"], row["checksum"])
        result = {
            "run_id": row["run_id"],
            "kind": kind,
            "job_id": job["job_id"],
            "state": job["state"],
            "checkpoint": job["checkpoint"],
            "error": job["error"],
            "profile_id": row["profile_id"],
            "created_at": row["created_at"],
            "asset_count": len(data["assets"]),
            "search_updated": bool(job["checkpoint"].get("search_updated", False)),
            "publication": "NOT_REQUESTED" if data.get("manual_missing") else "PENDING_M2_B",
        }
        target = job["checkpoint"].get("publication_target_revision")
        if target is not None:
            pointer = self.taxonomy.sources.pointer(tx)
            context = data.get("publication_context")
            if context == {key: pointer[key] for key in ("source_set_id", "activation_revision")}:
                current = tx.connection.execute(text(
                    "SELECT prediction_revision FROM tag_projections WHERE projection_id=:id"
                ), {"id": pointer["projection_id"]}).scalar()
                updated = current is not None and current >= target
                result["search_updated"] = updated
                result["publication"] = "PUBLISHED" if updated else "PENDING"
            else:
                result["publication"] = "SOURCE_CHANGED"
        if "device_execution" in data:
            state = self.vision.device_state(tx, row["run_id"])
            validate_device_state(data, state)
            recipe = self.vision.execution_recipe(tx, state["active_recipe_id"], state["fingerprint"])
            result["device_execution"] = {
                **data["device_execution"],
                "current": {
                    **state,
                    "device": recipe["device"],
                    "dtype": recipe["dtype"],
                    "provider": recipe["provider"],
                    "placement": recipe["placement"],
                },
            }
            if state["fallback_asset_id"]:
                events = self.store.audit_history(tx, row["run_id"], ["tags.run.device_fallback"])
                if events:
                    result["device_execution"]["current"]["fallback_stage"] = events[0]["data"]["stage"]
        return result

    def legacy_automatic_collection(self, tx, job_id, run_id, frozen):
        if (frozen.get("format_version") != 2 or frozen.get("scope_handoff_id")
                or not frozen.get("library_ids") or not frozen.get("publication_context")):
            return False
        groups = tx.connection.execute(text("""
            SELECT g.data_json,g.checksum FROM tag_source_prediction_groups g
            WHERE EXISTS (
                SELECT 1 FROM json_each(CASE WHEN json_valid(g.data_json)
                    THEN json_extract(g.data_json,'$.members') END)
                WHERE json_extract(value,'$.job_id')=:job AND json_extract(value,'$.run_id')=:run
            )
        """), {"job": job_id, "run": run_id})
        for raw, digest in groups:
            group = checked(raw, digest)
            selection = group["selection"]
            if (set(selection) == {"required", "include_hidden", "library_ids"}
                    and selection["include_hidden"] is False
                    and selection["library_ids"] == frozen["library_ids"]
                    and selection["required"] == frozen["assets"]
                    and group["publication_context"] == frozen["publication_context"]):
                return True
        return False

    def list_runs(self, tx):
        self.available()
        return sorted(
            [self.summary(tx, k, r) for k in (PREDICT, IMPORT) for r in self.owner(k).run_records(tx)],
            key=lambda x: (x["created_at"], x["run_id"]),
            reverse=True,
        )

    def check_overlap(self, tx, inputs, exclude_run=None):
        selected = {a["asset_id"] for a in inputs["assets"]}
        require(
            not active_prediction_assets(tx, inputs["profile_id"], selected, exclude_run), "PREDICTION_BUSY"
        )

    def retry(self, tx, job, allow_scope=False):
        kind = job["kind"]
        self.available(kind == PREDICT)
        owner = self.owner(kind)
        row = owner.run_record(tx, job["payload"]["run_id"])
        require(row["job_id"] == job["job_id"], "JOB_SUPERSEDED")
        frozen_input = checked(row["manifest_json"], row["checksum"])
        require(allow_scope or not frozen_input.get("scope_handoff_id"), "SCOPED_TAG_RETRY_REQUIRED")
        require(frozen_input["build_id"] == BUILD, "HANDLER_UNAVAILABLE")
        require(job["state"] in {"FAILED", "PARTIAL", "CANCELLED"}, "JOB_NOT_RETRYABLE")
        if kind == PREDICT:
            prefix = f"{RECOVERY_KEY}{row['run_id']}"
            require(not tx.connection.exec_driver_sql(
                "SELECT 1 FROM app_state WHERE name>=? AND name<? LIMIT 1",
                (prefix + ":", prefix + ";"),
            ).first(), "JOB_SUPERSEDED")
            self.check_overlap(tx, checked(row["manifest_json"], row["checksum"]), row["run_id"])
        if kind == PREDICT:
            p = self.taxonomy.profile(tx, row["profile_id"])
            require(
                self.taxonomy.sources.get(tx, p["model_source_id"])["state"] == "AVAILABLE",
                "SOURCE_SCOPE_UNAVAILABLE",
            )
        if frozen_input.get("manual_missing"):
            for asset in frozen_input["assets"]:
                completed = self.jobs.item_state(tx, job["job_id"], asset["asset_id"]) == "SUCCEEDED"
                self.scope_asset_guard(tx, frozen_input, asset, completed=completed)
        new = self.jobs.submit_tagging(
            tx,
            kind,
            {"run_id": row["run_id"], "payload_version": job["payload"].get("payload_version", 1)},
            job["job_id"],
        )
        owner.bind_job(tx, row["run_id"], new["job_id"])
        self.jobs.copy_successful_items(tx, job["job_id"], new["job_id"])
        return new

    def asset_tags(self, tx, aid, profile_id, cursor, limit):
        self.available()
        asset = self.assets.detail(tx, aid)
        legacy = self.taxonomy.observations(tx, aid, asset["sha256"])
        predicted = []
        coverage = "UNPROCESSED"
        pid = None
        if profile_id:
            profile = self.taxonomy.profile(tx, profile_id)
            assignment = self.taxonomy.assignment_view(tx, profile_id, aid)
            if not assignment and profile.get("active_in_source_set", profile.get("active")):
                cached = self.vision.cached(tx, asset["sha256"], profile["fingerprint"])
                if cached:
                    assignment = [{"state": "READY", "prediction_id": cached["prediction_id"]}]
            if assignment:
                coverage = assignment[0]["state"]
                pid = assignment[0]["prediction_id"]
                if pid:
                    row = self.vision.prediction(tx, pid)
                    out = self.vision.validated_output(tx, row, asset, profile["fingerprint"])
                    m = self.vision.manifest(tx, profile["fingerprint"])
                    require(
                        out["fingerprint"] == profile["fingerprint"]
                        and len(out["scores"]) == len(m["label_data"]),
                        "TAG_ARTIFACT_INVALID",
                    )
                    predicted = [
                        {
                            **label,
                            "score": score,
                            "origin_kind": "MODEL",
                            "prediction_id": pid,
                            "searchable": False,
                        }
                        for label, score in zip(m["label_data"], out["scores"], strict=True)
                    ]
        signature = checksum([aid, profile_id, pid, [(r["observation_id"]) for r in legacy]])
        offset = 0
        if cursor:
            try:
                sig, start = cursor.split(":")
                offset = int(start)
                require(sig == signature and offset >= 0, "CURSOR_STALE")
            except (ValueError, TypeError) as e:
                raise PVIError("INVALID_CURSOR", "分页无效", 400) from e
        total = max(len(legacy), len(predicted))
        next_cursor = f"{signature}:{offset + limit}" if offset + limit < total else None
        return {
            "confirmed": [],
            "predicted": predicted[offset : offset + limit],
            "legacy_observations": legacy[offset : offset + limit],
            "suppressed": [],
            "next_cursor": next_cursor,
            "coverage": coverage,
            "projection_version": None,
            "publication": "PENDING_M2_B",
        }

    def run(self, job, stopping):
        kind = job["kind"]
        jid = job["job_id"]
        token = job["lease_token"]
        rid = job["payload"]["run_id"]
        owner = self.owner(kind)

        def guard(tx):
            state = self.jobs.guard(tx, jid, token)
            self.available(kind == PREDICT)
            record = owner.run_record(tx, rid)
            require(record["job_id"] == jid, "LEASE_LOST")
            if kind == PREDICT:
                profile = self.taxonomy.profile(tx, record["profile_id"])
                require(
                    self.taxonomy.sources.get(tx, profile["model_source_id"])["state"] == "AVAILABLE",
                    "CAPABILITY_DISABLED",
                )
            require(not stopping.is_set() and not state["cancel_requested"], "TASK_CANCELLED")

        predictor = None
        execution = None
        recipe_id = None
        recipe = None
        success = 0
        timings = Counter(job["checkpoint"].get("attempt_timings", {}))

        def infer(asset, raw):
            nonlocal predictor, recipe, recipe_id
            stage = "LOAD"
            if execution:
                with self.store.read() as tx:
                    guard(tx)
                    if guarded_assets:
                        self.scope_asset_guard(tx, frozen, asset)
            try:
                resolved_recipe = recipe or m
                budget = self.live_gpu_budget if resolved_recipe.get("device") == "cuda:0" else None
                loaded = predictor is None
                if budget is not None:
                    budget.check(loading=loaded)
                if predictor is None:
                    started_loading = time.perf_counter()
                    timings["model_loads"] += 1
                    try:
                        if self.runtime_check:
                            self.runtime_check(m)
                        self.vision.verify(m)
                        predictor = self.factory(m, execution_recipe=recipe) if execution else self.factory(m)
                    finally:
                        timings["model_load_ms"] += (time.perf_counter() - started_loading) * 1000
                if execution or guarded_assets:
                    with self.store.read() as tx:
                        guard(tx)
                        if guarded_assets:
                            self.scope_asset_guard(tx, frozen, asset)
                stage = "INFERENCE"
                if budget is not None and loaded:
                    budget.check(loading=False, refresh=True)
                started_prediction = time.perf_counter()
                if hasattr(predictor, "predict_with_evidence"):
                    scores, evidence = predictor.predict_with_evidence(raw)
                else:
                    scores, evidence = predictor.predict(raw), None
                timings["predict_ms"] += (time.perf_counter() - started_prediction) * 1000
                timings["inferred"] += 1
                timings.update(getattr(predictor, "last_stage_ms", {}))
            except PVIError as exc:
                if not (
                    execution
                    and execution["policy"] == "AUTO"
                    and recipe["device"] == "cuda:0"
                    and exc.code in FALLBACK_ERRORS
                ):
                    raise
                if callable(getattr(predictor, "close", None)):
                    predictor.close()
                predictor = None
                if manual:
                    raise PVIError(
                        "MANUAL_REPLAN_REQUIRED", "补扫需重新选择执行设备", 409,
                        reason=exc.code, stage=stage,
                        gpu_budget={k: exc.details[k] for k in ("free_mib", "used_mib", "reserve_mib")
                                    if k in exc.details},
                    ) from exc
                cpu_id = execution["recipes"]["cpu"]
                with self.store.write() as tx:
                    guard(tx)
                    succeeded = self.jobs.item_counts(tx, jid).get("SUCCEEDED", 0)
                    if len(frozen["assets"]) - succeeded > CPU_FALLBACK_MAX_IMAGES:
                        raise PVIError(
                            "MODEL_CPU_FALLBACK_LIMIT", "CPU fallback capacity exceeded", 409, reason=exc.code
                        ) from exc
                    next_recipe = self.vision.execution_recipe(tx, cpu_id, frozen["fingerprint"])
                    self.vision.switch_to_cpu(tx, rid, recipe_id, cpu_id, exc.code, asset["asset_id"])
                    self.store.audit(
                        tx,
                        "tags.run.device_fallback",
                        rid,
                        {
                            "stage": stage,
                            "reason": exc.code,
                            "asset_id": asset["asset_id"],
                            "from_recipe_id": recipe_id,
                            "to_recipe_id": cpu_id,
                        },
                    )
                    if job.get("parallel_people"):
                        self.jobs.yield_claim(tx, jid, token)
                if job.get("parallel_people"):
                    raise PredictionYielded
                if cpu_id == pixai_compat.CPU:
                    from pvi_core.vision.device_policy import build_pixai_recipe
                    actual = build_pixai_recipe(m, pixai_compat.RUNTIME, "cpu")
                    require(next_recipe == pixai_compat.compatible_recipe(actual, device_verified=True),
                            "MODEL_EXECUTION_RECIPE_INVALID")
                    next_recipe = actual
                recipe_id, recipe = cpu_id, next_recipe
                with self.store.read() as tx:
                    guard(tx)
                    cached = self.vision.cached(tx, asset["sha256"], frozen["fingerprint"], recipe_id)
                    if cached:
                        self.vision.validated_output(tx, cached, asset, frozen["fingerprint"])
                        return cached, True
                return infer(asset, raw)
            if execution:
                with self.store.read() as tx:
                    guard(tx)
            return self.vision.prepare_output(
                asset,
                frozen["fingerprint"],
                m,
                scores,
                input_evidence=evidence,
                execution_recipe_id=recipe_id,
            ), False

        try:
            with self.store.read() as tx:
                guard(tx)
                row = owner.run_record(tx, rid)
                frozen = checked(row["manifest_json"], row["checksum"])
                manual = frozen.get("manual_missing")
                guarded_assets = bool(manual or frozen.get("scope_handoff_id"))
                require(frozen["build_id"] == BUILD, "HANDLER_UNAVAILABLE")
                require(
                    job["payload"].get("payload_version", 1) == frozen.get("format_version", 1)
                    and frozen.get("format_version", 1) in (1, 2, 3)
                    and bool(manual) == (frozen.get("format_version") == 3),
                    "HANDLER_UNAVAILABLE",
                )
                if frozen.get("format_version") == 2:
                    require(
                        "publication_context" in frozen
                        and type(frozen.get("source_registry_revision")) is int,
                        "HANDLER_UNAVAILABLE",
                    )
                m = self.vision.manifest(tx, frozen["fingerprint"]) if kind == PREDICT else None
                execution = frozen.get("device_execution")
                if execution:
                    state = self.vision.device_state(tx, rid)
                    validate_device_state(frozen, state)
                    recipe_id = state["active_recipe_id"]
                    recipe = self.vision.execution_recipe(tx, recipe_id, frozen["fingerprint"])
                    if recipe_id in pixai_compat.BRIDGED:
                        from pvi_core.vision.device_policy import build_pixai_recipe

                        m = self.vision.manifest(tx, pixai_compat.RUNTIME)
                        cap = pixai_compat.BRIDGED[recipe_id]
                        actual = build_pixai_recipe(m, pixai_compat.RUNTIME, "gpu" if cap else "cpu", capability=cap)
                        require(recipe == pixai_compat.compatible_recipe(actual, device_verified=True), "MODEL_EXECUTION_RECIPE_INVALID")
                        recipe = actual
                if manual:
                    require(
                        recipe_id == manual["target"]["recipe_id"]
                        and not frozen.get("publish_after_batch") and "publication_context" not in frozen,
                        "MODEL_EXECUTION_STATE_INVALID",
                    )
            failed = 0
            reused = 0
            last_publish = time.monotonic()
            publish_interval = 5.0
            changes_since_publish = 0
            # An interrupted publication already held the inference lane.
            # Resume inference before attempting the final publication again.
            prior_progress = job["checkpoint"]
            legacy_automatic = False
            automatic = bool(frozen.get("publish_after_batch"))
            if m and not automatic:
                with self.store.read() as tx:
                    legacy_automatic = self.legacy_automatic_collection(tx, jid, rid, frozen)
                automatic = legacy_automatic
            if legacy_automatic:
                with self.store.write() as tx:
                    guard(tx)
                    superseded = tx.connection.execute(text("""
                        UPDATE tag_source_builds SET state='SUPERSEDED'
                        WHERE job_id=:job AND state='RUNNING'
                    """), {"job": jid}).rowcount
                    if superseded or not prior_progress.get("legacy_automatic_continued"):
                        succeeded = self.jobs.items(tx, jid, limit=len(frozen["assets"]), states=["SUCCEEDED"])["items"]
                        counts = self.jobs.item_counts(tx, jid)
                        if succeeded:
                            record_pending(tx, frozen, self.store.revision(tx, "prediction"), count=len(succeeded),
                                           recover=True, asset_ids=[r["asset_id"] or r["item_key"] for r in succeeded])
                        self.jobs.checkpoint(tx, jid, token, {
                            "processed": sum(counts.values()), "succeeded": counts.get("SUCCEEDED", 0),
                            "failed": counts.get("FAILED", 0), "total": len(frozen["assets"]), "stage": "PREDICT",
                            "legacy_automatic_continued": True,
                            "search_updated": bool(prior_progress.get("search_updated")),
                        })
            defer_interim = bool(
                automatic or manual
                or prior_progress.get("defer_interim_publication")
                or prior_progress.get("stage") == "BUILD"
            )
            published = bool(job["checkpoint"].get("search_updated", False))
            for asset in frozen["assets"]:
                if frozen.get("scope_handoff_id"):
                    with self.store.write() as tx:
                        guard(tx)
                        if self.jobs.defer_scan(tx, job, frozen["scope_handoff_id"]):
                            return
                aid = asset["asset_id"]
                with self.store.read() as tx:
                    guard(tx)
                    completed = self.jobs.item_state(tx, jid, aid) == "SUCCEEDED"
                try:
                    if guarded_assets:
                        require(getattr(self, "scope_asset_guard", None), "HANDLER_UNAVAILABLE")
                        with self.store.read() as tx:
                            if manual:
                                self.scope_asset_guard(tx, frozen, asset, completed=completed)
                            else:
                                self.scope_asset_guard(tx, frozen, asset)
                    if completed:
                        if m:
                            with self.store.read() as tx:
                                cached = (
                                    self.vision.run_prediction(tx, rid, aid)
                                    if execution
                                    else self.vision.cached(tx, asset["sha256"], frozen["fingerprint"])
                                )
                                require(cached, "TAG_ARTIFACT_INVALID")
                                if execution:
                                    require(
                                        any(pixai_compat.accepts(frozen["fingerprint"], target, cached.get("execution_recipe_id"))
                                            for target in execution["recipes"].values()),
                                        "MODEL_EXECUTION_STATE_INVALID",
                                    )
                                self.vision.validated_output(tx, cached, asset, frozen["fingerprint"])
                        success += 1
                        reused += 1
                        continue
                    with self.store.read() as tx:
                        availability = self.assets.annotation_availability(tx, [aid]).get(aid, {})
                        require(
                            availability.get("readable")
                            and (frozen["include_hidden"] or not availability.get("hidden", True)),
                            "ASSET_NOT_AVAILABLE",
                        )
                        require(availability["sha256"] == asset["sha256"], "PREDICTION_INPUT_CHANGED")
                        if frozen["library_ids"]:
                            files = self.assets.detail(tx, aid)["files"]
                            require(
                                any(
                                    f["enabled"]
                                    and f["status"] == "AVAILABLE"
                                    and f["library_id"] in frozen["library_ids"]
                                    for f in files
                                ),
                                "ASSET_NOT_AVAILABLE",
                            )
                        catalog = self.store.revision(tx)
                        cached = (
                            self.vision.reusable_prediction(tx, asset["sha256"], frozen["fingerprint"], recipe_id)
                            if m
                            else None
                        )
                    if m:
                        require(
                            cached or not frozen.get("cache_only"),
                            "PREDICTION_CACHE_MISS",
                            "所选配方没有完整预测，已跳过推理",
                        )
                        source = (
                            self.assets.prediction_source(aid, library_id=manual["library_id"])
                            if manual else self.assets.prediction_source(aid)
                        )
                        started_input = time.perf_counter()
                        with (
                            source as raw,
                            verified_prediction_digest(raw, asset["sha256"]),
                        ):
                            timings["input_ms"] += (time.perf_counter() - started_input) * 1000
                            if cached:
                                with self.store.read() as tx:
                                    self.vision.validated_output(tx, cached, asset, frozen["fingerprint"])
                                output = cached
                            else:
                                output, cached = infer(asset, raw)
                    else:
                        payload, tags = self.assets.legacy_metadata(
                            aid, frozen["formats"], frozen["library_ids"]
                        )
                    started_commit = time.perf_counter()
                    with self.store.write() as tx:
                        guard(tx)
                        if not manual or "catalog_scope" not in manual:
                            require(catalog == self.store.revision(tx), "PREDICTION_INPUT_CHANGED")
                        if guarded_assets:
                            self.scope_asset_guard(tx, frozen, asset)
                        if m:
                            output = self.vision.save(tx, output)
                            if execution:
                                self.vision.record_run_prediction(tx, rid, aid, output["prediction_id"])
                            self.taxonomy.assignment(
                                tx, frozen["profile_id"], aid, "READY", prediction_id=output["prediction_id"]
                            )
                            self.store.bump(tx, "prediction")
                            if automatic:
                                record_pending(tx, frozen, self.store.revision(tx, "prediction"), asset_ids=[aid])
                        else:
                            self.taxonomy.import_tags(tx, asset, payload, tags)
                        self.jobs.item(tx, jid, token, aid, "SUCCEEDED", asset_id=aid)
                    timings["commit_ms"] += (time.perf_counter() - started_commit) * 1000
                    success += 1
                    changes_since_publish += 1
                    if m and cached:
                        reused += 1
                        timings["reused"] += 1
                except PredictionYielded:
                    raise
                except Exception as e:
                    if isinstance(e, PVIError) and e.code in {
                        "LEASE_LOST",
                        "TASK_CANCELLED",
                        "CAPABILITY_DISABLED",
                        "MODEL_CPU_FALLBACK_LIMIT",
                        "MANUAL_REPLAN_REQUIRED",
                        "MODEL_GPU_PRESSURE",
                        "MODEL_EXECUTION_STATE_INVALID",
                        "PREDICTOR_UNAVAILABLE",
                        "MODEL_MANIFEST_CHANGED",
                        "MODEL_MANIFEST_INVALID",
                        "MODEL_RUNTIME_MISMATCH",
                    }:
                        raise
                    if (isinstance(e, PVIError) and e.code == "PREDICTOR_RESOURCE_EXHAUSTED"
                            and recipe and recipe["device"] == "cpu"):
                        raise
                    code = (
                        "DISK_FULL"
                        if isinstance(e, OSError) and e.errno == errno.ENOSPC
                        else getattr(e, "code", "TAG_ITEM_FAILED")
                    )
                    if code == "TAG_ITEM_FAILED" and not failed:
                        origin = extract_tb(e.__traceback__)[-1]
                        logging.getLogger(__name__).warning(
                            "Tagger item failed (%s at %s:%d, OS error %s)", type(e).__name__,
                            os.path.basename(origin.filename), origin.lineno,
                            getattr(e, "winerror", getattr(e, "errno", None)),
                        )
                    with self.store.write() as tx:
                        guard(tx)
                        keep_ready = frozen.get("cache_only") and any(
                            current["state"] == "READY"
                            for current in self.taxonomy.assignment_view(tx, frozen["profile_id"], aid)
                        )
                        if m and not manual and not keep_ready and not (
                            frozen.get("scope_handoff_id")
                            and code
                            in {"PROTECTED_EVALUATION_ASSET", "PROTECTION_UNAVAILABLE", "ASSET_NOT_AVAILABLE"}
                        ):
                            self.taxonomy.assignment(
                                tx,
                                frozen["profile_id"],
                                aid,
                                "UNSUPPORTED"
                                if code
                                in {
                                    "PREDICTION_INPUT_UNSUPPORTED",
                                    "UNSUPPORTED_FORMAT",
                                    "FILE_TOO_LARGE",
                                    "IMAGE_TOO_LARGE",
                                }
                                else "FAILED",
                                code,
                            )
                            if automatic:
                                record_pending(tx, frozen, self.store.bump(tx, "prediction"), asset_ids=[aid])
                        self.jobs.item(tx, jid, token, aid, "FAILED", code, aid)
                    failed += 1
                    changes_since_publish += 1
                progress = {
                    **({"reused": reused} if frozen.get("scope_handoff_id") or frozen.get("cache_only") else {}),
                    "processed": success + failed,
                    "succeeded": success,
                    "failed": failed,
                    "total": len(frozen["assets"]),
                    "stage": "PREDICT" if m else "IMPORT",
                    "search_updated": published,
                    "defer_interim_publication": defer_interim,
                    **({"attempt_timings": {k: round(v, 2) for k, v in timings.items()},
                        "process_retry": job["checkpoint"].get("process_retry", 0),
                        "process_retry_reason": job["checkpoint"].get("process_retry_reason")} if m else {}),
                    **({"legacy_automatic_continued": True} if legacy_automatic else {}),
                }
                with self.store.write() as tx:
                    guard(tx)
                    self.jobs.checkpoint(tx, jid, token, progress)
                if (
                    m
                    and self.on_publish
                    and not defer_interim
                    and progress["processed"] < progress["total"]
                    and changes_since_publish
                    and (
                        time.monotonic() - last_publish >= publish_interval
                        or (changes_since_publish >= 50 and publish_interval == 5)
                    )
                ):
                    started = time.monotonic()
                    published = bool(self.on_publish(job, frozen["profile_id"], stopping)) or published
                    last_publish = time.monotonic()
                    elapsed = last_publish - started
                    defer_interim = elapsed >= 30
                    publish_interval = min(45.0, max(5.0, 2 * elapsed))
                    changes_since_publish = 0
                    with self.store.write() as tx:
                        guard(tx)
                        self.jobs.checkpoint(tx, jid, token, {
                            **progress, "search_updated": published,
                            "defer_interim_publication": defer_interim,
                        })
            if m and self.on_publish and not automatic and not manual:
                published = bool(self.on_publish(job, frozen["profile_id"], stopping)) or published
            with self.store.write() as tx:
                guard(tx)
                if automatic and success:
                    record_pending(tx, frozen, self.store.revision(tx, "prediction"), count=success, recover=True)
                self.jobs.checkpoint(
                    tx,
                    jid,
                    token,
                    {
                        **({"reused": reused} if frozen.get("scope_handoff_id") or frozen.get("cache_only") else {}),
                        "processed": success + failed,
                        "succeeded": success,
                        "failed": failed,
                        "total": len(frozen["assets"]),
                        "stage": "PUBLISH",
                        "search_updated": published,
                        **({"attempt_timings": {key: round(value, 2) for key, value in timings.items()},
                            "process_retry": job["checkpoint"].get("process_retry", 0),
                            "process_retry_reason": job["checkpoint"].get("process_retry_reason")} if m else {}),
                        **({"publication_target_revision": self.store.revision(tx, "prediction")} if automatic else {}),
                        **({"legacy_automatic_continued": True} if legacy_automatic else {}),
                    },
                )
                self.jobs.finish(
                    tx,
                    jid,
                    token,
                    "SUCCEEDED" if not failed else "PARTIAL" if success else "FAILED",
                    {"code": "TAG_ITEMS_FAILED", "message": "部分图片处理失败，可恢复原输入"}
                    if failed
                    else None,
                )
        except PredictionYielded:
            return
        except PVIError as e:
            if e.code == "LEASE_LOST":
                raise
            with self.store.write() as tx:
                if timings:
                    progress = self.jobs.guard(tx, jid, token)["checkpoint"]
                    self.jobs.checkpoint(tx, jid, token, progress | {
                        "attempt_timings": {key: round(value, 2) for key, value in timings.items()},
                    })
                if e.code == "TASK_CANCELLED" and stopping.is_set() and (job.get("parallel_people") or job.get("resume_on_stop")):
                    self.jobs.yield_claim(tx, jid, token)
                    return
                self.jobs.finish(
                    tx,
                    jid,
                    token,
                    "CANCELLED"
                    if e.code in {"TASK_CANCELLED", "CAPABILITY_DISABLED"}
                    else "PARTIAL"
                    if e.code in {"MODEL_GPU_PRESSURE", "PREDICTOR_RESOURCE_EXHAUSTED"} and success
                    else "FAILED",
                    {
                        "code": e.code,
                        "message": "标签任务未完成，已完成结果保留",
                        **(
                            {"gpu_reason": e.details["reason"]}
                            if e.code in {"MODEL_CPU_FALLBACK_LIMIT", "MANUAL_REPLAN_REQUIRED"}
                            else {}
                        ),
                        **({"gpu_stage": e.details["stage"], "gpu_budget": e.details["gpu_budget"]}
                           if e.code == "MANUAL_REPLAN_REQUIRED" else {}),
                        **({"gpu_budget": e.details} if e.code == "MODEL_GPU_PRESSURE" else {}),
                    },
                )
        finally:
            if predictor is not None and callable(getattr(predictor, "close", None)):
                try:
                    predictor.close()
                except Exception:
                    logging.getLogger(__name__).exception("Tagger cleanup failed after task settlement")
