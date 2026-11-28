"""No-model initialization: explicit CAS, durable build reuse, no model activation."""

from pvi_core.kernel.confirmed_initialization import VERSION, validate_guard
from pvi_core.kernel.tag_types import checked, checksum, require


class ConfirmedInitialization:
    def __init__(self, sources):
        self.s = sources

    def context(self, tx):
        p = self.s.tags.sources.pointer(tx)
        return dict(
            store_id=self.s.store.local_user(tx),
            catalog_revision=self.s.store.revision(tx),
            taxonomy_revision=self.s.store.revision(tx, "taxonomy"),
            source_registry_revision=self.s.store.revision(tx, "source_registry"),
            activation_revision=p["activation_revision"],
            active_source_set_id=p["source_set_id"],
            legacy_profile_id=p["legacy"]["profile_id"],
            expected_projection_id=p["projection_id"],
            capability_revision=self.s.store.revision(tx, "capability"),
        )

    def build(self, tx, bid):
        row = self.s.pub.build(tx, bid)
        f = checked(row["input_json"], row["checksum"])
        require(f["build_version"] == VERSION, "INIT_BUILD_MISMATCH", status=409)
        require(
            f["initialization_guard"]["expected_context"]["store_id"] == self.s.store.local_user(tx),
            "INIT_BUILD_MISMATCH",
            status=409,
        )
        j = self.s.jobs.get(tx, row["job_id"])
        require(
            j["kind"] == "workflows.tags.source_set_build" and j["payload"].get("build_id") == bid,
            "INIT_BUILD_MISMATCH",
            status=409,
        )
        return row, f, j

    def active(self, tx):
        values = []
        for job in self.s.jobs.active_kind(tx, "workflows.tags.source_set_build"):
            row = self.s.pub.build(tx, job["payload"]["build_id"])
            require(row["job_id"] == job["job_id"], "INIT_BUILD_MISMATCH", status=409)
            frozen = checked(row["input_json"], row["checksum"])
            if frozen["build_version"] == VERSION:
                self.build(tx, row["build_id"])
            values.append((row, frozen, job))
        return values

    def readiness(self, tx, build_id=None):
        self.s.tags.available()
        ctx = self.context(tx)
        pointer = self.s.tags.sources.pointer(tx)
        header = (
            self.s.pub.projection_record(tx, ctx["expected_projection_id"])
            if ctx["expected_projection_id"]
            else None
        )
        valid = False
        empty = False
        if header:
            self.s.g.projection_integrity(tx, ctx["expected_projection_id"])
            data = checked(header["data_json"], header["checksum"])
            if header["format_version"] == 3:
                empty = data["asset_count"] == 0
                valid = header["taxonomy_revision"] == ctx["taxonomy_revision"]
            else:
                require(
                    data.get("projection_id") == header["projection_id"]
                    and data.get("profile_id") == header["profile_id"],
                    "TAG_ARTIFACT_INVALID",
                )
        mode = (
            "SOURCE_SET_ACTIVE"
            if ctx["active_source_set_id"]
            else "LEGACY_ACTIVE"
            if ctx["legacy_profile_id"]
            else "NO_ACTIVE_SOURCE"
        )
        active = self.active(tx)
        legacy_jobs = self.s.jobs.active_kind(tx, "workflows.tags.project")
        blocked = bool(active or legacy_jobs)
        selected = (
            self.build(tx, build_id)
            if build_id
            else next((v for v in active if v[1]["build_version"] == VERSION), None)
        )
        info = None
        if selected:
            row, frozen, job = selected
            info = self.s.summary(tx, row["build_id"]) | {
                "is_current": bool(
                    valid and row["projection_id"] and row["projection_id"] == ctx["expected_projection_id"]
                ),
                "context_checksum": frozen["initialization_guard"]["context_checksum"],
            }
        reason = (
            "SOURCE_MANAGED"
            if mode != "NO_ACTIVE_SOURCE"
            else "INIT_BUILD_BUSY"
            if blocked
            else None
            if valid
            else "TAG_PROJECTION_PENDING"
        )
        state = (
            "SOURCE_MANAGED"
            if mode != "NO_ACTIVE_SOURCE"
            else ("READY_EMPTY" if empty else "READY_CONFIRMED")
            if valid
            else info["state"]
            if info
            else "BUILD_BLOCKED"
            if blocked
            else "NEEDS_PREPARATION"
        )
        return dict(
            initialization_schema_version=1,
            store_id=ctx["store_id"],
            mode=mode,
            status=state,
            projection_id=ctx["expected_projection_id"],
            projection_format=header["format_version"] if header else None,
            current=valid,
            reason_code=reason,
            legacy_profile_id=ctx["legacy_profile_id"],
            active_source_set_id=ctx["active_source_set_id"],
            members=pointer["members"],
            context=ctx,
            context_checksum=checksum(ctx),
            available_actions={
                "prepare_confirmed": {
                    "allowed": mode == "NO_ACTIVE_SOURCE" and not valid and not blocked,
                    "reason_code": reason,
                }
            },
            build=info,
        )

    def prepare(self, tx, body):
        self.s.tags.available()
        expected = validate_guard(body)
        current = self.context(tx)
        require(expected == current, "INIT_CONTEXT_CHANGED", "来源或数据已变化，请重读后确认", 409)
        require(
            current["active_source_set_id"] is None and current["legacy_profile_id"] is None,
            "INIT_SOURCE_MANAGED",
            "已有模型来源，请使用来源管理",
            409,
        )
        ready = self.readiness(tx)
        result = dict(
            initialization_schema_version=1,
            store_id=current["store_id"],
            mode="CONFIRMED_ONLY",
            context_checksum=body["context_checksum"],
            request_hash=checksum(body),
            target_source_set_id=None,
            projection_id=ready["projection_id"],
        )
        if ready["current"]:
            return 200, result | dict(outcome="NO_CHANGE", build_id=None, job_id=None)
        active = self.active(tx)
        require(
            not self.s.jobs.active_kind(tx, "workflows.tags.project"),
            "INIT_BUILD_BUSY",
            "已有旧投影任务，请查看任务",
            409,
        )
        for row, frozen, job in active:
            require(
                frozen["build_version"] == VERSION
                and frozen["initialization_guard"] == body
                and not job["cancel_requested"],
                "INIT_BUILD_BUSY",
                "已有构建，请查看任务",
                409,
            )
        if active:
            row, _, job = active[0]
            return 200, result | dict(outcome="REUSED", build_id=row["build_id"], job_id=job["job_id"])
        frozen = self.s.freeze(tx, None)
        frozen.update(build_version=VERSION, initialization_guard=body)
        value = self.s.queue(tx, frozen)
        return 202, result | dict(outcome="QUEUED", build_id=value["build_id"], job_id=value["job_id"])
