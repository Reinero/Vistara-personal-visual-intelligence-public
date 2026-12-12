"""S3 durable handoff; owns no model outputs and never rescans a library."""

import logging
import time
from concurrent.futures import ThreadPoolExecutor

from pvi_core.kernel.ingest_handoff import requested_members, validate_source_context
from pvi_core.kernel.tag_types import checked, checksum, require
from pvi_core.kernel.types import PVIError

ACTIVE = {"WAITING_INGEST", "WAITING", "QUEUED", "RUNNING", "PUBLISHING"}
TERMINAL_JOBS = {"SUCCEEDED", "FAILED", "PARTIAL", "CANCELLED"}
logger = logging.getLogger(__name__)


class IngestTagging:
    def __init__(self, store, assets, scopes, ingest, sources, projection, protection):
        self.store, self.assets, self.scopes, self.ingest = store, assets, scopes, ingest
        self.sources, self.projection, self.protection = sources, projection, protection
        self.tags, self.vision, self.tagging, self.jobs, self.g = (
            sources.tags,
            sources.vision,
            sources.tagging,
            sources.jobs,
            sources.g,
        )
        self.recovery_retry_after = {}

    def context(self, tx, require_compute=False):
        if require_compute:
            self.tagging.available(True)
        else:
            self.tags.available()
        pointer = self.tags.sources.pointer(tx)
        require(pointer["source_set_id"] and pointer["members"], "SOURCE_SET_NOT_ACTIVE", status=503)
        members = []
        for m in pointer["members"]:
            p = self.tags.profile(tx, m["profile_id"])
            require(
                self.tags.sources.get(tx, m["source_id"])["state"] == "AVAILABLE", "SOURCE_SCOPE_UNAVAILABLE"
            )
            members.append({**m, "fingerprint": p["fingerprint"]})
        mode = "SOURCE_SET" if self.sources.current_format3(tx) else "LEGACY_SINGLETON"
        return dict(
            mode=mode,
            source_set_id=pointer["source_set_id"],
            activation_revision=pointer["activation_revision"],
            source_registry_revision=self.store.revision(tx, "source_registry"),
            legacy_profile_id=pointer["legacy"]["profile_id"] if mode == "LEGACY_SINGLETON" else None,
            members=sorted(members, key=lambda m: m["source_id"]),
        )

    def run_scan_request(self, job, stopping):
        context = job["payload"]["tag_context"]
        if stopping.is_set():
            return
        with self.store.write() as tx:
            active = self.jobs.guard(tx, job["job_id"], job["lease_token"])
            if active["cancel_requested"]:
                self.jobs.finish(tx, job["job_id"], job["lease_token"], "CANCELLED")
                return
        try:
            self.preflight(context, stopping=stopping)
        except PVIError as exc:
            with self.store.write() as tx:
                active = self.jobs.guard(tx, job["job_id"], job["lease_token"])
                if active["cancel_requested"]:
                    self.jobs.finish(tx, job["job_id"], job["lease_token"], "CANCELLED")
                elif not stopping.is_set():
                    self.jobs.finish(tx, job["job_id"], job["lease_token"], "FAILED",
                                     {"code": exc.code, "message": exc.message,
                                      **{key: exc.details[key] for key in ("reason_code", "model_fingerprint")
                                         if key in exc.details}})
            return

        def handoff(tx, batch):
            self.jobs.publish_when_scanned(tx, batch["batch_id"])
            self.plan(tx, batch["batch_id"], context, "ON_ACCEPT")

        self.scopes.run(job, stopping, on_ready=handoff)

    def preflight(self, expected, *, stopping=None, source_errors=None, admissions=None):
        with self.store.read() as tx:
            require(self.matches(tx, expected, True), "SOURCE_CONTEXT_STALE")
            members = requested_members(expected)
            manifests = [self.vision.manifest(tx, m["fingerprint"]) for m in members]
        devices = []
        # Disk verification of the two independent models can overlap.
        # Native device checks still run in order under their own admission lock.
        with ThreadPoolExecutor(max_workers=2) as executor:
            verified = [executor.submit(self.vision.verify, model) for model in manifests]
            for member, model, ready in zip(members, manifests, verified, strict=True):
                try:
                    ready.result()
                    decision = self.tagging.check_admission(model, stopping=stopping)
                    if admissions is not None:
                        admissions[member["source_id"]] = (member["fingerprint"], decision)
                    if decision is not None:
                        devices.append(
                            {
                                "fingerprint": member["fingerprint"],
                                **{k: v for k, v in decision.items() if k != "recipes"},
                            }
                        )
                except PVIError as exc:
                    if source_errors is not None and exc.code != "TASK_CANCELLED":
                        source_errors[member["source_id"]] = PVIError(
                            exc.code, exc.message, exc.status,
                            **(exc.details | {"model_fingerprint": member["fingerprint"],
                                               "model_name": model.get("tagger_id")}),
                        )
                        continue
                    raise PVIError(
                        exc.code,
                        exc.message,
                        exc.status,
                        **(exc.details | {"model_fingerprint": member["fingerprint"], "model_name": model.get("tagger_id")}),
                    ) from exc
        return devices

    def matches(self, tx, expected, compute=False):
        validate_source_context(expected)
        return {k: v for k, v in expected.items() if k != "review_sources"} == self.context(tx, compute)

    def current(self, tx, context):
        try:
            return self.matches(tx, context)
        except PVIError:
            return False

    def plan(self, tx, batch_id, expected, origin):
        self.ingest.guard_auto_off(tx)
        require(self.matches(tx, expected, True), "SOURCE_CONTEXT_STALE")
        previous = self.scopes.intent(tx, batch_id=batch_id)
        require(not previous or previous["state"] not in ACTIVE, "HANDOFF_BUSY")
        intent = self.scopes.create_intent(tx, batch_id, expected, origin)
        self.scopes.control_batch(tx, batch_id)
        b = self.scopes.batch(tx, batch_id)
        if b["state"] in TERMINAL_JOBS and b["result_id"]:
            self.on_result(tx, batch_id, b["result_id"])
        return intent

    def on_result(self, tx, batch_id, result_id):
        intent = self.scopes.intent(tx, batch_id=batch_id)
        if not intent or intent["cancel_requested"]:
            return
        result = self.scopes.batch_result(tx, result_id)
        required = sorted(
            {
                item["asset_id"]: {"asset_id": item["asset_id"], "sha256": item["sha256"]}
                for item in result["items"]
                if item["state"] == "SUCCEEDED"
            }.values(),
            key=lambda a: a["asset_id"],
        )
        availability = self.assets.annotation_availability(tx, [a["asset_id"] for a in required])
        protection_error = None
        try:
            blocked = self.protection.blocked(tx, required)
        except PVIError as exc:
            protection_error = exc.code
            blocked = {a["asset_id"] for a in required}
        eligible, excluded = [], []
        for a in required:
            value = availability.get(a["asset_id"], {})
            reason = (
                protection_error
                if protection_error
                else "PROTECTED_EVALUATION_ASSET"
                if a["asset_id"] in blocked
                else "ASSET_HIDDEN"
                if value.get("hidden")
                else "ASSET_NOT_AVAILABLE"
                if not value.get("readable") or value.get("sha256") != a["sha256"]
                else None
            )
            (excluded if reason else eligible).append({**a, "reason": reason} if reason else a)
        pool = dict(
            batch_id=batch_id,
            result_id=result_id,
            context_checksum=intent["checksum"],
            required=required,
            eligible=eligible,
            excluded=excluded,
            protection_error=protection_error,
        )
        self.scopes.add_handoff(tx, intent["intent_id"], result_id, pool)

    def owned(self, tx, hid):
        h = self.scopes.handoff(tx, hid)
        intent = self.scopes.intent(tx, identity=h["intent_id"])
        require(intent and h["pool"]["context_checksum"] == intent["checksum"], "HANDOFF_CORRUPT")
        return h, intent

    def asset_guard(self, tx, frozen, asset, *, completed=False):
        if "manual_missing" in frozen:
            from pvi_core.workflows.manual_tag_prediction import asset_reason, check_context

            manual = frozen["manual_missing"]
            check_context(self, tx, manual)
            require(asset in frozen["assets"] and manual["profile_id"] == frozen["profile_id"]
                    and frozen["library_ids"] == [manual["library_id"]]
                    and manual["target"]["fingerprint"] == frozen["fingerprint"], "SELECTION_STALE")
            require(asset["asset_id"] not in self.protection.blocked(tx, [asset]), "PROTECTED_EVALUATION_ASSET")
            reason = asset_reason(tx, manual, asset, pending=None if completed else True)
            require(not reason, reason or "ASSET_NOT_AVAILABLE")
            return
        hid = frozen.get("scope_handoff_id")
        if not hid:
            return
        h, intent = self.owned(tx, hid)
        require(not intent["cancel_requested"], "TASK_CANCELLED")
        require(asset in h["pool"]["eligible"], "HANDOFF_CORRUPT")
        require(asset["asset_id"] not in self.protection.blocked(tx, [asset]), "PROTECTED_EVALUATION_ASSET")
        value = self.assets.annotation_availability(tx, [asset["asset_id"]]).get(asset["asset_id"], {})
        require(
            value.get("readable")
            and not value.get("hidden", True)
            and value.get("sha256") == asset["sha256"],
            "ASSET_NOT_AVAILABLE",
        )

    def publication_mode(self, tx, frozen):
        hid = frozen.get("scope_handoff_id")
        if not hid:
            return None
        _, intent = self.owned(tx, hid)
        if (
            intent["cancel_requested"]
            or "review_sources" in intent["context"]
            or not self.current(tx, intent["context"])
        ):
            return "BLOCKED"
        return intent["context"]["mode"]

    def build_guard(self, tx, job_id):
        if not job_id:
            return
        hid = self.scopes.handoff_for_publication(tx, job_id)
        if not hid:
            try:
                job = self.jobs.get(tx, job_id)
            except PVIError as exc:
                if exc.code == "JOB_NOT_FOUND":
                    return
                raise
            if job["kind"] == "workflows.tags.predict":
                frozen = checked(
                    self.vision.run_record(tx, job["payload"]["run_id"])["manifest_json"],
                    self.vision.run_record(tx, job["payload"]["run_id"])["checksum"],
                )
                hid = frozen.get("scope_handoff_id")
        if hid:
            h, intent = self.owned(tx, hid)
            require(not intent["cancel_requested"], "TASK_CANCELLED")
            require(self.current(tx, intent["context"]), "SUPERSEDED")
            require(not self.protection.blocked(tx, h["pool"]["eligible"]), "PROTECTED_EVALUATION_ASSET")

    def dispatch(self, tx, hid):
        h, intent = self.owned(tx, hid)
        if intent["cancel_requested"]:
            self.scopes.update_handoff(tx, hid, state="CANCELLED")
            return
        self.tagging.available(True)
        require(self.current(tx, intent["context"]), "SOURCE_CONTEXT_STALE")
        require(not h["pool"].get("protection_error"), "PROTECTION_UNAVAILABLE")
        self.ingest.guard_auto_off(tx)
        for a in h["pool"]["eligible"]:
            self.asset_guard(tx, {"scope_handoff_id": hid}, a)
        if not h["pool"]["eligible"]:
            self.scopes.update_handoff(tx, hid, state="PARTIAL", error_code="NO_ELIGIBLE_ASSETS")
            self.scopes.update_intent(tx, intent["intent_id"], state="PARTIAL")
            return
        group = self.sources.create_scoped_group(tx, hid, intent["context"], h["pool"]["eligible"])
        self.scopes.link_handoff(tx, hid, group_id=group["group_id"])
        self.scopes.update_handoff(tx, hid, state="QUEUED", error_code=None)
        self.scopes.update_intent(tx, intent["intent_id"], state="RUNNING")

    def _freeze_handoff(self, tx, h, intent):
        group = self.sources.group(tx, h["group_id"])["input"]
        hid = h["handoff_id"]
        require(
            intent["current_handoff_id"] == hid
            and group["selection"].get("scope_handoff_id") == hid
            and group["selection"]["required"] == h["pool"]["eligible"]
            and group["source_set_id"] == intent["context"]["source_set_id"],
            "HANDOFF_CORRUPT",
        )
        return self.sources.freeze(
            tx, group["source_set_id"], automatic=True,
            publication_runs={m["run_id"]: hid for m in group["members"]},
        )

    def coverage(self, tx, h, intent):
        if not self.current(tx, intent["context"]):
            return "STALE_CONTEXT"
        try:
            projection = self.g.projection(tx, paged=True)
            if h["target_watermark"] is None or projection["prediction_revision"] < h["target_watermark"]:
                return "PENDING"
            ready = 0
            members = requested_members(intent["context"])
            eligible = h["pool"]["eligible"]
            load = projection.get("load_assets")
            for start in range(0, len(eligible), 1024):
                ids = [asset["asset_id"] for asset in eligible[start : start + 1024]]
                data = load(ids) if load else projection["data"]
                for m in members:
                    view = data["source_views"][m["source_id"]] if "source_views" in data else data
                    ready += sum(bool(view["assets"].get(aid, {}).get("ready")) for aid in ids)
            total = len(eligible) * len(members)
            return "CURRENT" if ready == total else "PARTIAL_COVERAGE"
        except PVIError:
            return "PENDING"

    def sync(self, tx, hid):
        h, intent = self.owned(tx, hid)
        if h["state"] == "WAITING":
            self.dispatch(tx, hid)
            h = self.scopes.handoff(tx, hid)
        if not h["group_id"]:
            return
        group = self.sources.group(tx, h["group_id"])
        if group["state"] in {"QUEUED", "RUNNING"}:
            self.scopes.update_handoff(tx, hid, state=group["state"])
            return
        if intent["cancel_requested"]:
            self.scopes.update_handoff(tx, hid, state="CANCELLED")
            self.scopes.update_intent(tx, intent["intent_id"], state="CANCELLED")
            return
        self.tags.available()
        if h["target_watermark"] is None:
            self.scopes.update_handoff(tx, hid, target_watermark=self.store.revision(tx, "prediction"))
            h = self.scopes.handoff(tx, hid)
        manual = "review_sources" in intent["context"]
        if manual and not h["publication_job_id"]:
            state = group["state"] if not h["pool"]["excluded"] else "PARTIAL"
            self.scopes.update_handoff(tx, hid, state=state, publication_state="NOT_REQUESTED")
            self.scopes.update_intent(tx, intent["intent_id"], state=state)
            if state == "SUCCEEDED" and self.jobs.scan_option(tx, "publish", intent["batch_id"]):
                review = self.review_publication(tx, intent["batch_id"])
                self.review_publication(tx, intent["batch_id"], review["review"])
            return
        if manual:
            job = self.jobs.get(tx, h["publication_job_id"])
            if job["state"] not in TERMINAL_JOBS:
                return
            if job["state"] != "SUCCEEDED":
                self.scopes.update_handoff(
                    tx, hid, state="FAILED", publication_state="FAILED", error_code="PUBLICATION_FAILED"
                )
                self.scopes.update_intent(tx, intent["intent_id"], state="FAILED")
                return
        publication = self.coverage(tx, h, intent)
        # A retry can reuse both receipts without advancing the prediction revision.
        # The first inline build may have covered only one of those runs.
        missing_members = (
            publication == "PARTIAL_COVERAGE"
            and intent["context"]["mode"] == "SOURCE_SET"
            and not manual
            and group["state"] == "SUCCEEDED"
        )
        if (publication == "PENDING" or missing_members) and not h["publication_job_id"]:
            self.build_guard_for_handoff(tx, h, intent)
            if intent["context"]["mode"] == "SOURCE_SET":
                f = self._freeze_handoff(tx, h, intent)
                f["scope_handoff_id"] = hid
                queued = self.sources.queue(tx, f)
            else:
                f = self.projection.freeze(tx, intent["context"]["legacy_profile_id"])
                f["scope_handoff_id"] = hid
                queued = self.projection.queue_frozen(tx, f)
            self.scopes.link_handoff(tx, hid, job_id=queued["job_id"])
            self.scopes.update_handoff(tx, hid, state="PUBLISHING", publication_state="PENDING")
            self.scopes.update_intent(tx, intent["intent_id"], state="PUBLISHING")
            return
        if publication == "PENDING" and h["publication_job_id"]:
            job = self.jobs.get(tx, h["publication_job_id"])
            if job["state"] not in TERMINAL_JOBS:
                return
            publication = "FAILED"
        state = (
            "SUCCEEDED"
            if group["state"] == "SUCCEEDED" and publication == "CURRENT" and not h["pool"]["excluded"]
            else "PARTIAL"
        )
        error_code = (
            "SOURCE_CONTEXT_STALE"
            if publication == "STALE_CONTEXT"
            else "PUBLICATION_FAILED"
            if publication == "FAILED"
            else "TAG_ITEMS_INCOMPLETE"
            if group["state"] != "SUCCEEDED"
            else None
        )
        self.scopes.update_handoff(tx, hid, state=state, publication_state=publication, error_code=error_code)
        self.scopes.update_intent(tx, intent["intent_id"], state=state)

    def build_guard_for_handoff(self, tx, h, intent):
        require(self.current(tx, intent["context"]), "SOURCE_CONTEXT_STALE")
        require(not intent["cancel_requested"], "TASK_CANCELLED")
        require(not self.protection.blocked(tx, h["pool"]["eligible"]), "PROTECTED_EVALUATION_ASSET")

    def reconcile(self):
        with self.store.read() as tx:
            identities = self.scopes.handoffs(tx, active_only=True)
        self.recovery_retry_after = {k: v for k, v in self.recovery_retry_after.items() if k in identities}
        for hid in identities:
            if time.monotonic() < self.recovery_retry_after.get(hid, 0):
                continue
            try:
                with self.store.write() as tx:
                    h = self.scopes.handoff(tx, hid)
                    if h["state"] in ACTIVE:
                        self.sync(tx, hid)
            except Exception as exc:
                code = getattr(exc, "code", "HANDOFF_FAILED")
                if code in {"PREDICTION_BUSY", "MODEL_CHECK_BUSY"}:
                    with self.store.read() as tx:
                        handoff, owner = self.owned(tx, hid)
                    if handoff["state"] == "WAITING" and "review_sources" in owner["context"]:
                        self.recovery_retry_after[hid] = time.monotonic() + 3
                        continue
                try:
                    with self.store.write() as tx:
                        h = self.scopes.handoff(tx, hid)
                        self.scopes.update_handoff(
                            tx,
                            hid,
                            state="FAILED",
                            error_code=code,
                            publication_state="STALE_CONTEXT" if code == "SOURCE_CONTEXT_STALE" else "FAILED",
                        )
                        self.scopes.update_intent(tx, h["intent_id"], state="FAILED")
                except Exception:
                    # Do not rewrite an unverified owner or let one damaged record stop all jobs.
                    self.recovery_retry_after[hid] = time.monotonic() + 5
                    logger.warning("Ingest tag recovery deferred for %s (%s)", hid, code)

    def any_live(self, tx):
        for hid in self.scopes.handoffs(tx):
            h = self.scopes.handoff(tx, hid)
            if h["group_id"] and self.sources.group(tx, h["group_id"])["state"] in {"QUEUED", "RUNNING"}:
                return True
            if (
                h["publication_job_id"]
                and self.jobs.get(tx, h["publication_job_id"])["state"] not in TERMINAL_JOBS
            ):
                return True
        return False

    def live(self, tx, intent):
        if not intent or not intent["current_handoff_id"]:
            return False
        h = self.scopes.handoff(tx, intent["current_handoff_id"])
        if h["group_id"] and self.sources.group(tx, h["group_id"])["state"] in {"QUEUED", "RUNNING"}:
            return True
        return bool(
            h["publication_job_id"]
            and self.jobs.get(tx, h["publication_job_id"])["state"] not in TERMINAL_JOBS
        )

    def cancel(self, tx, batch_id):
        intent = self.scopes.intent(tx, batch_id=batch_id)
        if (
            not intent
            or intent["cancel_requested"]
            or (intent["state"] not in ACTIVE and not self.live(tx, intent))
        ):
            return
        self.scopes.update_intent(tx, intent["intent_id"], cancel_requested=1, state="CANCELLED")
        if intent["current_handoff_id"]:
            h = self.scopes.handoff(tx, intent["current_handoff_id"])
            if h["group_id"]:
                for m in self.sources.group(tx, h["group_id"])["members"]:
                    self.jobs.cancel(tx, m["job_id"])
            if h["publication_job_id"]:
                self.jobs.cancel(tx, h["publication_job_id"])
            self.scopes.update_handoff(
                tx, h["handoff_id"], state="CANCELLED", target_watermark=self.store.revision(tx, "prediction")
            )
        self.scopes.control_batch(tx, batch_id)

    def retry_tags(self, tx, batch_id):
        self.ingest.guard_auto_off(tx)
        self.tagging.available(True)
        intent = self.scopes.intent(tx, batch_id=batch_id)
        require(intent and intent["current_handoff_id"], "HANDOFF_NOT_READY")
        require(not self.live(tx, intent), "HANDOFF_BUSY")
        require(self.current(tx, intent["context"]), "SOURCE_CONTEXT_STALE")
        h = self.scopes.handoff(tx, intent["current_handoff_id"])
        require(
            not (h["state"] == "SUCCEEDED" and self.coverage(tx, h, intent) == "CURRENT"),
            "BATCH_NOT_RETRYABLE",
        )
        self.scopes.update_intent(tx, intent["intent_id"], cancel_requested=0, state="WAITING")
        for a in h["pool"]["eligible"]:
            self.asset_guard(tx, {"scope_handoff_id": h["handoff_id"]}, a)
        if h["group_id"]:
            group = self.sources.group(tx, h["group_id"])
            if group["state"] != "SUCCEEDED":
                group = self.sources.retry_group(tx, h["group_id"], allow_scope=True)
                self.scopes.link_handoff(tx, h["handoff_id"], group_id=group["group_id"])
            self.scopes.update_handoff(
                tx,
                h["handoff_id"],
                state="RUNNING",
                error_code=None,
                publication_job_id=None,
                target_watermark=None,
                publication_state="PENDING",
            )
        else:
            self.scopes.update_handoff(tx, h["handoff_id"], state="WAITING", error_code=None)
        self.scopes.control_batch(tx, batch_id)

    def decorate(self, tx, base):
        intent = self.scopes.intent(tx, batch_id=base["batch_id"])
        base = base | {"scan_paused": self.jobs.scan_paused(tx,base["batch_id"]),
                       "scan_held": self.jobs.scan_held(tx,base["batch_id"])}
        if not intent:
            return base | {"requested_mode": "IMPORT_ONLY"}
        h = self.scopes.handoff(tx, intent["current_handoff_id"]) if intent["current_handoff_id"] else None
        tag_state = h["state"] if h else "CANCELLED" if intent["cancel_requested"] else "WAITING_INGEST"
        pub_state = h["publication_state"] if h else "NOT_REQUESTED"
        group = self.sources.group(tx, h["group_id"]) if h and h["group_id"] else None
        members = group["members"] if group else []
        if group:
            tag_state = group["state"]
        live = self.live(tx, intent)
        if h and not self.tags.enabled:
            pub_state = "FAILED"
        elif h and not self.current(tx, intent["context"]):
            pub_state = "STALE_CONTEXT"
        elif (h and group and tag_state == "SUCCEEDED" and not h["pool"]["excluded"]
              and not intent["cancel_requested"] and pub_state == "NOT_REQUESTED"
              and self.jobs.scan_option(tx, "publish", base["batch_id"])):
            pub_state = "PENDING"
        elif h and "review_sources" in intent["context"] and h["publication_state"] == "FAILED":
            pub_state = "FAILED"
        elif (
            h
            and h["group_id"]
            and not ("review_sources" in intent["context"] and not h["publication_job_id"])
        ):
            checked_publication = self.coverage(tx, h, intent)
            pub_state = (
                checked_publication
                if checked_publication != "PENDING" or live or h["state"] in ACTIVE
                else "FAILED"
            )
        state = base["state"]
        if state in TERMINAL_JOBS:
            if (h and h["state"] in ACTIVE) or (not h and intent["state"] in ACTIVE) or live:
                state = "RUNNING"
            elif (
                state == "SUCCEEDED"
                and tag_state == "SUCCEEDED"
                and (
                    pub_state == "CURRENT"
                    or ("review_sources" in intent["context"] and pub_state == "NOT_REQUESTED")
                )
                and h
                and not h["pool"]["excluded"]
                and not intent["cancel_requested"]
            ):
                state = "SUCCEEDED"
            elif base["counts"]["succeeded"]:
                state = "PARTIAL"
        actions = dict(base["available_actions"])
        actions["cancel"] = {
            "allowed": actions["cancel"]["allowed"] or intent["state"] in ACTIVE or self.live(tx, intent)
        }
        actions["retry"] = {
            "allowed": state != "SUCCEEDED"
            and base["ingest_state"] in TERMINAL_JOBS
            and not live
            and (
                actions["retry"]["allowed"]
                or intent["state"] in {"FAILED", "PARTIAL", "CANCELLED"}
                or pub_state == "FAILED"
            )
        }
        if base["ingest_state"] == "SUCCEEDED":
            # Match retry_tags admission without loading weights or performing IO on a read.
            # Metadata remains readable when prediction is disabled after a partial batch.
            try:
                self.tagging.available(True)
            except PVIError as exc:
                actions["retry"] = {"allowed": False, "reason_code": exc.code}
            else:
                if not self.current(tx, intent["context"]):
                    actions["retry"] = {"allowed": False, "reason_code": "SOURCE_CONTEXT_STALE"}
        return (
            base
            | {
                "available_actions": actions,
                "cancel_requested": bool(base["cancel_requested"] or intent["cancel_requested"]),
            }
            | {
                "state": state,
                "requested_mode": "IMPORT_AND_TAGS" if intent["origin"] == "ON_ACCEPT" else "IMPORT_ONLY",
                "tagging_state": tag_state,
                "publication_state": pub_state,
                "intent_id": intent["intent_id"],
                "source_context": intent["context"],
                "source_names": {
                    m["source_id"]: self.tags.sources.get(tx, m["source_id"])["display_name"]
                    for m in intent["context"]["members"]
                },
                "intent_origin": intent["origin"],
                "handoff_id": h["handoff_id"] if h else None,
                "prediction_group_id": h["group_id"] if h else None,
                "publication_job_id": h["publication_job_id"] if h else None,
                "tag_pool_counts": {k: len(h["pool"][k]) for k in ("required", "eligible", "excluded")}
                if h
                else None,
                "tag_error_code": h["error_code"] if h else None,
                "source_progress": [
                    {
                        "source_id": m["source_id"],
                        "profile_id": m["profile_id"],
                        "run_id": m["run_id"],
                        "job_id": m["job_id"],
                        "state": m["job"]["state"],
                        "error_code": (m["job"]["error"] or {}).get("code"),
                        "reused_pairs": m["job"]["checkpoint"].get("reused", 0),
                        **m["progress"],
                    }
                    for m in members
                ],
                "tag_exclusions": h["pool"]["excluded"] if h else [],
            }
        )

    def review_publication(self, tx, batch_id, expected=None):
        intent = self.scopes.intent(tx, batch_id=batch_id)
        require(
            intent and "review_sources" in intent["context"] and self.current(tx, intent["context"]),
            "SOURCE_CONTEXT_STALE",
        )
        hid = intent["current_handoff_id"]
        h, _ = self.owned(tx, hid)
        require(
            h["state"] == "SUCCEEDED" and not h["publication_job_id"] and h["group_id"], "BATCH_NOT_READY"
        )
        frozen = self._freeze_handoff(tx, h, intent)
        digest = checksum([batch_id, h["group_id"], frozen])
        if expected is None:
            return {
                "review": digest,
                "coverage": self.sources.coverage(frozen, h["pool"]["eligible"], tx=tx),
                "previous_projection": frozen["expected_projection_id"],
            }
        require(expected == digest, "SELECTION_STALE", "发布输入已变化，请重新预览")
        self.build_guard_for_handoff(tx, h, intent)
        frozen["scope_handoff_id"] = hid
        queued = self.sources.queue(tx, frozen)
        self.scopes.link_handoff(tx, hid, job_id=queued["job_id"])
        self.scopes.update_handoff(tx, hid, state="PUBLISHING", publication_state="PENDING")
        self.scopes.update_intent(tx, intent["intent_id"], state="PUBLISHING")
        return queued
