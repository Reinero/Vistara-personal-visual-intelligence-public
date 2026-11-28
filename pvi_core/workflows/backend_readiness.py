"""Ephemeral backend diagnostics; verification never runs inference or changes facts."""

import hashlib
from threading import BoundedSemaphore

from pvi_core.kernel.tag_types import checksum
from pvi_core.kernel.types import PVIError

_verification_slot = BoundedSemaphore(1)


class BackendReadiness:
    def __init__(self, container):
        self.c = container

    @staticmethod
    def actions(reason, models, profiles):
        if reason == "CAPABILITY_DISABLED":
            return ["Enable taxonomy and vision_tagger in the runtime config, then explicitly restart"]
        if reason == "PREDICTOR_UNAVAILABLE":
            return ["Stop backend, install the model-declared runtime dependencies, then restart"]
        if reason == "MODEL_GPU_UNAVAILABLE":
            return ["Check the model's GPU runtime and device support, then rerun readiness_check"]
        if reason == "MODEL_EXECUTION_RECIPE_REQUIRED":
            return ["Use a registered recipe compatible with the policy, or restore FIXED in the runtime config"]
        if reason == "SOURCE_SET_NOT_ACTIVE":
            if models == []:
                return ["Stop backend; pvi tags register-model --manifest MANIFEST --config CONFIG"]
            if profiles == []:
                return ["vocabularies", "create_vocabulary", "create_profile"]
            return ["profiles", "create_source_set", "preview_source_set", "activate_source_set", "job"]
        return ["predictors", "profiles", "source_context", "readiness_check"]

    def snapshot(self):
        c = self.c
        online = c.store.worker_online()
        schema = c.store.schema_version()
        visual = self.visual_status()
        with c.store.read() as tx:
            modules = {
                "taxonomy": c.tags.enabled,
                "vision_tagger": c.tagging.enabled,
                "collections": c.collections.enabled,
                "vision": c.settings.modules.vision,
            }
            context, reason = None, None
            models = c.taggers.models(tx) if c.tags.enabled else None
            inventory_error = None
            try:
                profiles = c.tags.profiles(tx) if c.tags.enabled else None
            except PVIError as exc:
                profiles, inventory_error = None, exc.code
            try:
                context = c.ingest_tagging.context(tx, True)
                invalid = {
                    m["fingerprint"]: m.get("reason_code")
                    for m in models or []
                    if not m.get("available", True)
                }
                reason = next(
                    (invalid[m["fingerprint"]] for m in context["members"] if m["fingerprint"] in invalid),
                    None,
                )
            except PVIError as exc:
                reason = exc.code
            auto = c.tag_governance.settings(tx)["auto_process_new"]
            try:
                c.tags.available()
                projection = c.tag_governance.projection_status(tx)
            except PVIError as exc:
                projection = {"current": False, "reason_code": exc.code}
            guard = {
                "epoch": c.store.epoch(tx),
                "capability": c.store.revision(tx, "capability"),
                "modules": modules,
                "runtime_available": c.tagging.runtime_available,
                "context": context,
            }
            return {
                "readiness_version": 1,
                "store_id": c.store.local_user(tx),
                "schema": schema,
                "config_digest": hashlib.sha256(c.settings.model_dump_json().encode()).hexdigest(),
                "identity": checksum(guard),
                "modules": modules,
                "worker_online": online,
                "limits": {
                    "images": c.settings.images.model_dump(),
                    "jobs": c.settings.jobs.model_dump(),
                    "display_cache": c.settings.display_cache.model_dump(),
                    "model_inputs": c.settings.model_inputs.model_dump(),
                },
                "catalogue": {"ready": True, "reason_code": None},
                "import": {
                    "auto_process_new": auto,
                    "ready": online and not auto,
                    "reason_code": "AUTO_PROCESS_CONFLICT" if auto else None if online else "WORKER_OFFLINE",
                    "next_actions": ["ingest_options", "prepare_import"],
                },
                "inventory": {
                    "models": None if models is None else len(models),
                    "profiles": None if profiles is None else len(profiles),
                    "reason_code": inventory_error or (None if c.tags.enabled else "CAPABILITY_DISABLED"),
                    "invalid_models": [
                        {"fingerprint": m["fingerprint"], "reason_code": m["reason_code"]}
                        for m in models or []
                        if not m.get("available", True)
                    ],
                },
                "tagging": {
                    "request_available": reason is None,
                    "execution_available": reason is None and online,
                    "ready": False,
                    "source_context": context,
                    "reason_code": reason or ("MODEL_CHECK_REQUIRED" if online else "WORKER_OFFLINE"),
                    "verification": "NOT_RUN",
                    "inference_tested": False,
                    "models_verified": False,
                    "device_policy": c.settings.model_device_policy,
                    "next_actions": self.actions(reason, models, profiles),
                },
                "tag_search": {"ready": projection["current"], "reason_code": projection["reason_code"]},
                "visual_search": visual,
            }

    def visual_status(self):
        status = self.c.search.status()
        return {"ready": status["available"], "reason_code": status["reason_code"], "experimental": True}

    @staticmethod
    def finish(report):
        auto = report["import"]["auto_process_new"]
        tagging = report["tagging"]
        conflict = auto and tagging["request_available"]
        report["batch_tagging"] = {
            "ready": tagging["ready"] and not auto,
            "reason_code": "AUTO_PROCESS_CONFLICT"
            if conflict
            else tagging["reason_code"],
            "next_actions": ["prediction_settings", "set_prediction_settings"]
            if conflict
            else tagging["next_actions"],
        }
        return report

    def report(self, check_models=False):
        before = self.snapshot()
        if not check_models or not before["tagging"]["request_available"]:
            return self.finish(before)
        if not _verification_slot.acquire(blocking=False):
            before["tagging"].update(reason_code="MODEL_CHECK_BUSY", verification="BUSY")
            return self.finish(before)
        try:
            try:
                # Existing admission hashes all active model files and checks the
                # declared runtime; it neither constructs a predictor nor infers.
                devices = self.c.ingest_tagging.preflight(before["tagging"]["source_context"])
            except PVIError as exc:
                after = self.snapshot()
                after["tagging"].update(
                    ready=False,
                    verification="FAIL",
                    models_verified=False,
                    reason_code=exc.code,
                    failed_model_fingerprint=exc.details.get("model_fingerprint"),
                )
                if "device_plan" in exc.details:
                    after["tagging"]["device_rejection"] = exc.details["device_plan"]
                return self.finish(after)
            after = self.snapshot()
            if before["identity"] != after["identity"]:
                after["tagging"].update(verification="STALE", reason_code="READINESS_CONTEXT_CHANGED")
                return self.finish(after)
            after["tagging"].update(
                ready=after["tagging"]["execution_available"],
                models_verified=True,
                verification="PASS",
                device_plans=devices,
                reason_code=None if after["worker_online"] else "WORKER_OFFLINE",
            )
            return self.finish(after)
        finally:
            _verification_slot.release()
