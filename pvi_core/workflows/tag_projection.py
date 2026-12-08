"""Frozen projection construction, atomic activation, correction and query workflows."""

import time
from collections import OrderedDict
from itertools import chain
from threading import Lock

from pvi_core.assets.query_types import uses_people_order
from pvi_core.kernel.tag_types import canonical, checked, checksum, require
from pvi_core.kernel.types import PVIError, now, uid
from pvi_core.taxonomy.explanation import explain

KIND = "workflows.tags.project"


class TagProjectionWorkflows:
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

        self._ordered_hits = OrderedDict()
        self._ordered_hits_lock = Lock()

    def freeze(self, tx, profile_id, activate=False, selection=None, confirm_partial=True):
        self.g.available()
        active = self.g.active(tx)
        profile = self.tags.profile(tx, profile_id) if profile_id else None
        model = self.vision.manifest(tx, profile["fingerprint"]) if profile else None
        vocabulary = self.tags.vocabulary(tx, profile["vocabulary_version"]) if profile else None
        from pvi_core.workflows.tag_publication_scope import bounded_publication_assets

        catalog = self.assets.tag_snapshot(tx)
        assignments = self.tags.assignment_records(tx, profile_id) if profile_id else []
        refs = self.vision.publication_outputs(tx, profile, assignments) if profile else []
        required = selection["assets"] if selection else []
        corrections = self.g.history(tx, all_scopes=True)
        assets = bounded_publication_assets(
            catalog, required, corrections, [{"assignments": assignments, "outputs": refs}],
        )
        require(
            confirm_partial or {a["asset_id"] for a in required} <= {r["asset_id"] for r in refs},
            "PREDICTION_COVERAGE_INCOMPLETE",
        )
        return {
            "format_version": 1,
            "build_version": "tag-projection-v2",
            "assignments": assignments,
            "profile": profile,
            "model": model,
            "vocabulary": vocabulary,
            "assets": assets,
            "outputs": refs,
            "concepts": self.g.concepts(tx),
            "corrections": corrections,
            "taxonomy_revision": self.store.revision(tx, "taxonomy"),
            "prediction_revision": self.store.revision(tx, "prediction"),
            "catalog_revision": self.store.revision(tx),
            "activation_revision": active["activation_revision"],
            "previous_profile_id": active["profile_id"],
            "activate": activate,
            "required": required,
            "confirm_partial": confirm_partial,
        }

    def queue_frozen(self, tx, frozen, *, purpose=None):
        # Equal pending rebuild inputs share one immutable build/job; failed targets require explicit retry.
        digest = checksum(frozen)
        for old in self.g.builds_for_checksum(tx, digest):
            if old["job_id"] and self.jobs.get(tx, old["job_id"])["state"] in {"QUEUED", "RUNNING"}:
                return {
                    "build_id": old["build_id"],
                    "job_id": old["job_id"],
                    "state": self.jobs.get(tx, old["job_id"])["state"],
                }
        bid = uid()
        job = self.jobs.submit_tagging(tx, KIND, {"build_id": bid, **({"purpose": purpose} if purpose else {})})
        self.g.add_build(
            tx,
            {
                "build_id": bid,
                "job_id": job["job_id"],
                "input_json": canonical(frozen),
                "checksum": digest,
                "projection_id": None,
                "created_at": now(),
            },
        )
        return {"build_id": bid, "job_id": job["job_id"], "state": job["state"]}

    def activate(self, tx, pid, data):
        self.g.available()
        require(len(self.tags.sources.pointer(tx)["members"]) <= 1, "SOURCE_SET_UPGRADE_REQUIRED")
        selection = self.tagging.selection(data["selection_id"])
        active = self.g.active(tx)
        require(
            active["activation_revision"] == data["expected_activation_revision"],
            "PROFILE_ACTIVATION_CONFLICT",
        )
        require(
            selection["profile_id"] == pid and selection["catalog_revision"] == self.store.revision(tx),
            "SELECTION_STALE",
        )
        return self.queue_frozen(tx, self.freeze(tx, pid, True, selection, data["confirm_partial"]))

    def rebuild(self, tx, upgrade=False, *, purpose=None):
        if upgrade or self.source_sets.current_format3(tx):
            return self.source_sets.rebuild(tx, purpose=purpose)
        return self.queue_frozen(tx, self.freeze(tx, self.g.active(tx)["profile_id"]), purpose=purpose)

    def after_facts(self, tx):
        try:
            return self.rebuild(tx)
        except PVIError as e:
            return {"projection_status": "BLOCKED", "reason_code": e.code}

    def correct(self, tx, data):
        self.assets.detail(tx, data["asset_id"])
        event = self.g.correct(tx, data)
        return event | {"rebuild": self.after_facts(tx)}

    def correct_source(self, tx, data):
        self.assets.detail(tx, data["asset_id"])
        labels = None
        if data["scope"] == "SOURCE" and data["action"] != "RETRACT" and data.get("expected_profile_id"):
            p = self.tags.profile(tx, data["expected_profile_id"])
            labels = self.vision.manifest(tx, p["fingerprint"])["label_data"]
        event = self.g.source_corrections.correct(tx, data, labels)
        return event | {"rebuild": self.after_facts(tx)}

    def batch(self, tx, items):
        self.g.available()
        require(0 < len(items) <= 200, "VALIDATION_ERROR", status=422)
        results = []
        changed = False
        for data in items:
            try:
                self.assets.detail(tx, data["asset_id"])
                event = self.g.correct(tx, data)
                changed = True
                results.append({"asset_id": data["asset_id"], "ok": True, "event": event})
            except PVIError as e:
                results.append(
                    {
                        "asset_id": data["asset_id"],
                        "ok": False,
                        "error": {"code": e.code, "message": e.message},
                    }
                )
        return {"results": results, "rebuild": self.after_facts(tx) if changed else None}

    def compute(self, frozen, guard):
        require(frozen["build_version"] in {"tag-projection-v1", "tag-projection-v2"}, "HANDLER_UNAVAILABLE")
        by_id = {a["asset_id"]: a for a in frozen["assets"]}

        from contextlib import closing

        def outputs(packs):
            rows = frozen["outputs"]
            for start in range(0, len(rows), 32):
                with self.store.read() as tx:
                    validate = self.vision.output_validator(tx, frozen["profile"]["fingerprint"], packs=packs)
                    for row in rows[start:start + 32]:
                        guard()
                        require(row["asset_id"] in by_id, "TAG_ARTIFACT_INVALID")
                        out = validate(row, by_id[row["asset_id"]])
                        yield row["asset_id"], (row, out["scores"])

        with closing(self.vision.pack_readers()) as packs:
            data = self.g.compile(frozen, outputs(packs))
        require(
            frozen["confirm_partial"]
            or {a["asset_id"] for a in frozen["required"]}
            <= {aid for aid, r in data["assets"].items() if r["ready"]},
            "PREDICTION_COVERAGE_INCOMPLETE",
        )
        return data

    def run(self, job, stopping):
        jid, token = job["job_id"], job["lease_token"]

        def guard():
            with self.store.read() as tx:
                state = self.jobs.guard(tx, jid, token)
                self.g.available()
                require(not state["cancel_requested"] and not stopping.is_set(), "TASK_CANCELLED")

        with self.store.read() as tx:
            build = self.g.build_record(tx, job["payload"]["build_id"])
            require(build["job_id"] == jid, "LEASE_LOST")
            frozen = checked(build["input_json"], build["checksum"])
        try:
            guard()
            data = self.compute(frozen, guard)
            with self.store.write() as tx:
                state = self.jobs.guard(tx, jid, token)
                self.g.available()
                require(not state["cancel_requested"] and not stopping.is_set(), "TASK_CANCELLED")
                version = self.g.publish(tx, build, data)
                self.jobs.checkpoint(
                    tx,
                    jid,
                    token,
                    {"projection_id": version, "processed": len(data["assets"]), "search_updated": True},
                )
                if self.store.revision(tx, "prediction") > frozen["prediction_revision"]:
                    followup = self.after_facts(tx)
                    state = self.jobs.guard(tx, jid, token)
                    self.jobs.checkpoint(tx, jid, token, {**state["checkpoint"], "rebuild": followup})
                self.jobs.finish(tx, jid, token, "SUCCEEDED")
        except PVIError as e:
            if e.code == "LEASE_LOST":
                raise
            with self.store.write() as tx:
                if e.code == "TASK_CANCELLED" and getattr(stopping, "held", False):
                    self.jobs.yield_claim(tx, jid, token)
                    return
                if e.code == "SUPERSEDED" and self.tags.enabled:
                    followup = self.after_facts(tx)
                    state = self.jobs.guard(tx, jid, token)
                    self.jobs.checkpoint(tx, jid, token, {**state["checkpoint"], "rebuild": followup})
                self.jobs.finish(
                    tx,
                    jid,
                    token,
                    "CANCELLED"
                    if e.code in {"TASK_CANCELLED", "SUPERSEDED", "CAPABILITY_DISABLED"}
                    else "FAILED",
                    {"code": e.code, "message": e.message},
                )

    def retry(self, tx, job):
        self.g.available()
        row = self.g.build_record(tx, job["payload"]["build_id"])
        require(
            row["job_id"] == job["job_id"] and job["state"] in {"FAILED", "CANCELLED"}, "JOB_NOT_RETRYABLE"
        )
        frozen = checked(row["input_json"], row["checksum"])
        require(not frozen.get("scope_handoff_id"), "SCOPED_TAG_RETRY_REQUIRED")
        active = self.g.active(tx)
        require(
            frozen["activation_revision"] == active["activation_revision"]
            and frozen["previous_profile_id"] == active["profile_id"],
            "PROFILE_ACTIVATION_CONFLICT",
        )
        require(frozen["taxonomy_revision"] == self.store.revision(tx, "taxonomy"), "QUERY_CONTEXT_CHANGED")
        new = self.jobs.submit_tagging(tx, KIND, job["payload"], job["job_id"])
        self.g.bind_build_job(tx, row["build_id"], new["job_id"])
        return new

    def incremental(self, job, pid, stopping):
        if not self.tags.enabled:
            return
        with self.store.read() as tx:
            run = self.vision.run_record(tx, job["payload"]["run_id"])
            inputs = checked(run["manifest_json"], run["checksum"])
            if inputs.get("manual_missing"):
                return
            use_source = self.source_sets.current_format3(tx)
            scope_mode = self.scope_publication_mode(tx, inputs) if inputs.get("scope_handoff_id") else None
            if scope_mode == "BLOCKED":
                return
        if scope_mode != "LEGACY_SINGLETON" and ("publication_context" in inputs or use_source):
            return self.source_sets.incremental(job, pid, stopping)
        with self.store.read() as tx:
            if self.g.active(tx)["profile_id"] != pid:
                return
            frozen = self.freeze(tx, pid)
            try:
                current = self.g.projection(tx, False, paged=True)
            except PVIError as e:
                if e.code not in {"TAG_PROJECTION_PENDING", "TAG_ARTIFACT_INVALID"}:
                    raise
                current = None
            if current and current["prediction_revision"] == frozen["prediction_revision"]:
                return

        def guard():
            with self.store.read() as tx:
                state = self.jobs.guard(tx, job["job_id"], job["lease_token"])
                require(not state["cancel_requested"] and not stopping.is_set(), "TASK_CANCELLED")
                self.g.available()

        data = self.compute(frozen, guard)
        with self.store.write() as tx:
            state = self.jobs.guard(tx, job["job_id"], job["lease_token"])
            require(not state["cancel_requested"] and not stopping.is_set(), "TASK_CANCELLED")
            build = {
                "build_id": uid(),
                "job_id": job["job_id"],
                "input_json": canonical(frozen),
                "checksum": checksum(frozen),
                "projection_id": None,
                "created_at": now(),
            }
            self.g.add_build(tx, build)
            try:
                version = self.g.publish(tx, build, data)
                # The publication receipt is part of the pointer commit, even if the caller
                # is interrupted before acknowledging the returned version.
                self.jobs.checkpoint(
                    tx,
                    job["job_id"],
                    job["lease_token"],
                    {**state["checkpoint"], "projection_id": version, "search_updated": True},
                )
                return version
            except PVIError as e:
                if e.code not in {"SUPERSEDED", "PROFILE_ACTIVATION_CONFLICT"}:
                    raise
                if e.code == "SUPERSEDED":
                    self.rebuild(tx)

    def settings(self, tx, data):
        if data["auto_process_new"] and getattr(self, "scope_guard", None):
            self.scope_guard(tx)
        pointer = self.tags.sources.pointer(tx)
        if self.source_sets.current_format3(tx) or data.get("expected_active_source_set_id") is not None:
            if data.get("expected_active_source_set_id") is None:
                require(len(pointer["members"]) <= 1, "SOURCE_SET_UPGRADE_REQUIRED")
                require(
                    data["expected_active_profile_id"] == pointer["legacy"]["profile_id"],
                    "PROFILE_ACTIVATION_CONFLICT",
                )
                data = {**data, "expected_active_source_set_id": pointer["source_set_id"]}
            return self.source_sets.settings(tx, data)
        if data["auto_process_new"]:
            self.tagging.available(True)
        scope = data["library_scope"]
        for lid in scope["ids"]:
            self.assets.library(tx, lid)
        old = self.g.settings(tx)
        baseline = (
            self.g.auto_baseline(tx)
            if old["auto_process_new"] and data["auto_process_new"]
            else {a["asset_id"] for a in self.assets.tag_snapshot(tx)}
        )
        return self.g.set_settings(tx, {**data, "baseline": sorted(baseline)})

    def reconcile(self):
        if not self.tags.enabled or not self.tagging.enabled:
            return
        with self.store.read() as tx:
            use_source = self.source_sets.current_format3(tx)
        if use_source:
            return self.source_sets.reconcile()
        with self.store.read() as tx:
            settings = self.g.settings(tx)
            if settings["auto_process_new"] and getattr(self, "scope_guard", None):
                self.scope_guard(tx)
            active = self.g.active(tx)
            if (
                not settings["auto_process_new"]
                or not active["profile_id"]
                or settings["expected_active_profile_id"] != active["profile_id"]
            ):
                return
            key = (self.store.revision(tx), settings["revision"], active["profile_id"])
            if getattr(self, "_reconcile_key", None) == key:
                return
            pid = active["profile_id"]
            baseline = self.g.auto_baseline(tx)
            done = {r["asset_id"] for r in self.tags.assignment_records(tx, pid)}
            existing = {
                a["asset_id"]
                for r in self.vision.run_records(tx)
                if r["profile_id"] == pid
                for a in checked(r["manifest_json"], r["checksum"])["assets"]
            }
            ids = []
            cursor = None
            scope = settings["library_scope"]
            libs = scope["ids"] if scope["mode"] == "FIXED_IDS" else []
            if scope["mode"] == "FIXED_IDS":
                enabled = {
                    library["library_id"] for library in self.assets.libraries(tx) if library["enabled"]
                }
                libs = [lid for lid in libs if lid in enabled]
                if not libs:
                    return
            while True:
                page = self.assets.list_assets(tx, libs, False, "imported_asc", cursor, 200)
                ids.extend(
                    a["asset_id"] for a in page["items"] if a["asset_id"] not in done | existing | baseline
                )
                cursor = page["next_cursor"]
                if not cursor:
                    break
            revision = settings["revision"]
        if not ids:
            self._reconcile_key = key
            return
        preview = self.tagging.preview({"profile_id": pid, "asset_ids": ids, "include_hidden": False})
        with self.store.write() as tx:
            current = self.g.settings(tx)
            if current["revision"] != revision or not current["auto_process_new"]:
                return
            self.tagging.queue(
                tx,
                "workflows.tags.predict",
                {
                    "profile_id": pid,
                    "selection_id": preview["selection_id"],
                    "expected_catalog_revision": preview["catalog_revision"],
                },
            )
            self._reconcile_key = key

    @staticmethod
    def uses_model(node):
        if node is None:
            return False
        if node["kind"] == "predicate":
            return node["field"] not in {"user", "source"}
        if node["kind"] == "not":
            return TagProjectionWorkflows.uses_model(node["child"])
        return any(TagProjectionWorkflows.uses_model(n) for n in node["children"])

    def check_legacy_scope(self, tx, root, scope):
        require(
            not (
                scope == "EFFECTIVE"
                and len(self.tags.sources.pointer(tx)["members"]) > 1
                and self.uses_model(root)
            ),
            "SOURCE_SET_UPGRADE_REQUIRED",
        )

    def query(
        self,
        tx,
        text,
        context,
        version=1,
        scope=None,
        cursor=None,
        limit=50,
        expected_taxonomy=None,
        expected_catalog=None,
        expression=None,
        deadline=None,
        empty_scope=False,
        explanations=True,
        prediction_scope=None,
        read_cache=None,
        navigation=None,
        candidate_ids=None,
        page_offset=None,
    ):
        from pvi_core.kernel.navigation import clamped_page_offset

        scope = self.g.mode(version, scope)
        initial_catalog = self.store.revision(tx)
        initial_asset_user = self.store.revision(tx, "asset_user")
        browse_filters = None
        if "browse_filters" in context:
            from pvi_core.assets.query_types import BrowseFilters

            browse_filters = BrowseFilters.model_validate(context["browse_filters"])
            context = context | {"browse_filters": browse_filters.model_dump(mode="json")}
        self.g.available()
        if expected_taxonomy is not None:
            require(expected_taxonomy == self.store.revision(tx, "taxonomy"), "QUERY_CONTEXT_CHANGED")
        if expected_catalog is not None:
            require(expected_catalog == self.store.revision(tx), "QUERY_CONTEXT_CHANGED")
        normalized = self.g.normalize(tx, text, expression)
        tag_status = context.get("tag_status")
        if getattr(self, "query_guard", None):
            if text:
                self.query_guard(tx, text)
            self.query_guard(tx, normalized["canonical_text"])
        check_status = bool(tag_status)
        if tag_status in {"has_tags","no_tags"} and not self.tags.sources.pointer(tx)["projection_id"]:
            check_status = False
        from pvi_core.taxonomy.multi_source_query import expression_atoms

        atoms = expression_atoms(normalized["expression"]["root"])
        presence = context.get("label_presence") or (
            tag_status if tag_status in {"has_tags", "no_tags"} else None
        )
        readiness = tag_status if tag_status in {"ready", "not_ready"} else None
        tag_order = bool(context.get("order_by_tags"))
        simple_tag_order = (
            tag_order and browse_filters is not None and browse_filters.group_by == "none"
            and browse_filters.sort_keys in ([], ["tags_asc"], ["tags_desc"])
        )
        indexed = (
            (not tag_status or presence is not None or readiness is not None)
            and bool(atoms or presence or readiness or simple_tag_order)
            and all(atom["field"] in {"raw_tag", "canonical"} for atom in atoms)
        )
        streamed = (
            version == 3 and read_cache is None and candidate_ids is None
            and (not tag_order or simple_tag_order and indexed)
            and (navigation is None or (indexed and browse_filters is not None))
        )
        projection, data, source_meta = self.query_data(
            tx, version, scope, prediction_scope,
            check_status or bool(context.get("order_by_tags")) or self.uses_model(normalized["expression"]["root"]),
            read_cache, paged=streamed,
        )
        from pvi_core.workflows.browse_tag_masks import published_index

        sort_index = None
        if streamed and simple_tag_order:
            if projection.get("prepare_assets"):
                sort_index = published_index(self.g, tx, projection)
            else:
                streamed = False

        if version != 3:
            self.check_legacy_scope(tx, normalized["expression"]["root"], scope)
        basis = {
            "query": normalized["canonical_text"],
            "scope": scope,
            "version": version,
            "context": context,
            "projection": projection["projection_id"],
            "catalog": self.store.revision(tx),
            "taxonomy": self.store.revision(tx, "taxonomy"),
            "capability": self.store.revision(tx, "capability"),
            "empty_scope": empty_scope,
            "source_context": source_meta,
            **({"asset_user": initial_asset_user} if browse_filters is not None else {}),
            **(
                {"tag_aliases_revision": normalized["tag_aliases_revision"]}
                if "tag_aliases_revision" in normalized
                else {}
            ),
        }
        if browse_filters and uses_people_order(browse_filters.model_dump()):
            from pvi_core.people.catalog import gallery_revision
            basis["people"] = gallery_revision(tx)
        signature = checksum(basis)
        match_context = self.g.match_context(data) if explanations or version != 3 else None
        if navigation is not None and not projection.get("prepare_assets"):
            streamed = False
        from pvi_core.workflows.tag_query_pages import (
            filter_status, indexed_stream_page, navigation_slice, stream_page,
        )

        order_keys = None
        if sort_index is not None:
            index_key = (signature, projection["checksum"], self.g.repo.read_integrity(tx))
            with self._ordered_hits_lock:
                have_order = index_key in self._ordered_hits
            if not have_order:
                order_keys = sort_index.label_order_keys(data["resolved_source_ids"])
                if order_keys is None:
                    streamed = False
                    projection, data, _ = self.query_data(tx, version, scope, prediction_scope, True)
                    if explanations:
                        match_context = self.g.match_context(data)

        if streamed:
            offset = page_offset or 0
            if cursor:
                try:
                    sig, value = cursor.split(":")
                    offset = int(value)
                    require(sig == signature and offset >= 0, "CURSOR_STALE")
                except (ValueError, TypeError) as e:
                    raise PVIError("INVALID_CURSOR", "分页无效", 400) from e
            expression = normalized["expression"]

            def ordered():
                if empty_scope:
                    return iter(())
                rows = self._ordered_query_assets(tx, context, browse_filters)
                if sort_index is None:
                    return rows
                keys = order_keys if order_keys is not None else sort_index.label_order_keys(data["resolved_source_ids"])
                reverse = browse_filters.sort_keys == ["tags_desc"]
                assets = sorted((row["asset_id"] for row in rows), reverse=reverse)
                def rank(aid):
                    position = sort_index.positions.get(aid)
                    return keys[position] if position is not None else 0

                ordered_assets = [(aid, rank(aid)) for aid in assets]
                tagged = sorted((pair for pair in ordered_assets if pair[1]), key=lambda pair: pair[1], reverse=reverse)
                return ({"asset_id": aid} for aid, _ in chain(tagged, (pair for pair in ordered_assets if not pair[1])))

            if projection.get("prepare_assets") and indexed and browse_filters is not None:
                index = published_index(self.g, tx, projection)
                key = (signature, projection["checksum"], self.g.repo.read_integrity(tx))
                with self._ordered_hits_lock:
                    cached = self._ordered_hits.get(key)
                    if cached is not None:
                        self._ordered_hits.move_to_end(key)
                anchor = navigation["current_asset_id"] if navigation is not None else None
                if cached is None:
                    page, offset, hit_count, unknown, coverage, ordered_ids, target = indexed_stream_page(
                        ordered(), index, data, expression, scope, offset=offset, limit=limit,
                        clamp=page_offset is not None, deadline=deadline, navigation=navigation,
                        presence=presence, readiness=readiness,
                    )
                    if ordered_ids is not None:
                        with self._ordered_hits_lock:
                            self._ordered_hits[key] = (tuple(ordered_ids), unknown, coverage)
                            if len(self._ordered_hits) > 8:
                                self._ordered_hits.popitem(last=False)
                    if navigation is not None:
                        require(target is not None, "NAVIGATION_CURRENT_UNAVAILABLE")
                        limit = len(page)
                else:
                    ordered_ids, unknown, coverage = cached
                    hit_count = len(ordered_ids)
                    if navigation is not None:
                        try:
                            position = ordered_ids.index(anchor)
                        except ValueError:
                            position = None
                        target, offset, limit = navigation_slice(position, hit_count, navigation)
                    elif page_offset is not None:
                        offset = clamped_page_offset(offset, hit_count, limit)
                    page = [{"asset_id": aid} for aid in ordered_ids[offset : offset + limit]]
            elif projection.get("prepare_assets") and indexed:
                index = published_index(self.g, tx, projection)
                page, offset, hit_count, unknown, coverage, *_ = indexed_stream_page(
                    ordered(), index, data, expression, scope, offset=offset, limit=limit,
                    clamp=page_offset is not None, deadline=deadline, collect=False,
                    presence=presence, readiness=readiness,
                )
            else:
                page, offset, hit_count, unknown, coverage = stream_page(
                    ordered(), context, data, expression, scope, offset=offset,
                    limit=limit, clamp=page_offset is not None, deadline=deadline,
                    model_atoms=self.uses_model(expression["root"]),
                    load_data=projection.get("prepare_assets"),
                )
            if browse_filters is not None and page:
                hydrated = self.assets.browse_candidates(
                    tx, browse_filters.model_dump() | {"cursor": None, "limit": len(page)},
                    [row["asset_id"] for row in page],
                )["items"]
                ordered_ids = [row["asset_id"] for row in page]
                if sort_index is not None:
                    by_id = {row["asset_id"]: row for row in hydrated}
                    require(set(by_id) == set(ordered_ids), "QUERY_CONTEXT_CHANGED")
                    hydrated = [by_id[aid] for aid in ordered_ids]
                require([row["asset_id"] for row in hydrated] == ordered_ids, "QUERY_CONTEXT_CHANGED")
                page = hydrated
        else:
            assets_key = ("assets", canonical(context), empty_scope, initial_catalog)
            cached_assets = read_cache.get(assets_key) if read_cache is not None else None
            allowed = cached_assets if cached_assets is not None else []
            after = None
            while not empty_scope and cached_assets is None:
                if deadline is not None:
                    require(time.monotonic() < deadline, "COUNT_BUDGET_EXCEEDED")
                if browse_filters is not None:
                    page = self.assets.browse(tx, browse_filters.model_dump() | {"cursor": after, "limit": 10000})
                else:
                    page = self.assets.list_assets(
                        tx,
                        context["library_ids"],
                        context["include_hidden"],
                        context.get("sort", "imported_desc"),
                        after,
                        10000,  # Internal bounded snapshot scan; public gallery pages remain <=200.
                    )
                allowed.extend(page["items"])
                after = page["next_cursor"]
                require(len(allowed) <= 100000, "QUERY_TOO_LARGE", status=413)
                if not after:
                    break
            if read_cache is not None:
                read_cache[assets_key] = allowed
            allowed = filter_status(context, data, allowed, scope)
            hits = []
            unknown = 0
            if version == 3:
                from pvi_core.taxonomy.candidate_counts import CandidateCounts

                if normalized["expression"]["root"] is None:
                    hits = allowed
                else:
                    key = ("truth_index", id(data), id(allowed))
                    index = read_cache.get(key) if read_cache is not None else None
                    if index is None:
                        index = CandidateCounts(data, allowed, deadline, "COUNT_BUDGET_EXCEEDED")
                        if read_cache is not None:
                            read_cache[key] = index
                    positive, negative = index.expression(normalized["expression"]["root"], scope)
                    mask = positive.to_bytes((len(allowed) + 7) // 8, "little")
                    hits = [a for i, a in enumerate(allowed) if mask[i // 8] & (1 << (i % 8))]
                    unknown = len(allowed) - (positive | negative).bit_count()
                if deadline is not None:
                    require(time.monotonic() < deadline, "COUNT_BUDGET_EXCEEDED")
            for asset in allowed if version != 3 else []:
                if deadline is not None:
                    require(time.monotonic() < deadline, "COUNT_BUDGET_EXCEEDED")
                value = self.g.match(data, asset, normalized["expression"], scope, match_context)
                if value is True:
                    hits.append(asset)
                elif value is None:
                    unknown += 1
            if context.get("order_by_tags"):
                views = [view["assets"] for view in data["source_views"].values()]

                def tags_for(asset):
                    return tuple(sorted({
                        tag["raw_tag"].casefold()
                        for rows in views
                        for tag in rows.get(asset["asset_id"], {}).get("predicted", [])
                    }))

                explicit = next((key for key in browse_filters.sort_keys if key.startswith("tags_")), None) if browse_filters else None
                decorated = [(asset, tags_for(asset)) for asset in hits]
                if explicit:
                    decorated.sort(key=lambda pair: pair[1], reverse=explicit == "tags_desc")
                    decorated.sort(key=lambda pair: (pair[0].get("tag_sort_rank", 0), not pair[1]))
                else:
                    decorated.sort(key=lambda pair: (not pair[1], pair[1], pair[0]["asset_id"]))
                hits = [asset for asset, _ in decorated]
            offset = clamped_page_offset(page_offset, len(hits), limit) if page_offset is not None else 0
            if cursor:
                try:
                    sig, value = cursor.split(":")
                    offset = int(value)
                    require(sig == signature and offset >= 0, "CURSOR_STALE")
                except (ValueError, TypeError) as e:
                    raise PVIError("INVALID_CURSOR", "分页无效", 400) from e
            if navigation is not None:
                from pvi_core.kernel.navigation import film_window, target_position

                position = next(
                    (i for i, a in enumerate(hits) if a["asset_id"] == navigation["current_asset_id"]), None
                )
                require(position is not None, "NAVIGATION_CURRENT_UNAVAILABLE")
                target = target_position(position, len(hits), navigation["action"])
                if navigation.get("filmstrip"):
                    offset, limit = film_window(len(hits), target)
                else:
                    offset = max(0, target - 1)
                    limit = min(len(hits), target + 2) - offset
            page = (
                hits[offset : offset + limit]
                if candidate_ids is None
                else [a for a in hits if a["asset_id"] in set(candidate_ids)]
            )
            hit_count = len(hits)
        require(
            self.store.revision(tx) == initial_catalog
            and self.store.revision(tx, "asset_user") == initial_asset_user
            and self.store.revision(tx, "taxonomy") == projection["taxonomy_revision"],
            "QUERY_CONTEXT_CHANGED",
        )
        if explanations:
            if load_data := projection.get("prepare_assets"):
                data = load_data(a["asset_id"] for a in page)
                match_context = self.g.match_context(data)
            page = [
                a | explain(self.g, data, a, normalized["expression"], scope, match_context) for a in page
            ]
        statuses = [
            "READY"
            if data["assets"].get(a["asset_id"], {}).get("ready")
            else data["assets"].get(a["asset_id"], {}).get("coverage_state", "UNPROCESSED")
            for a in (allowed if version != 3 else ())
        ]
        extra = {}
        if version == 3:
            from pvi_core.taxonomy.multi_source_query import statistics

            if not streamed:
                coverage = (
                    statistics(data, allowed, normalized["expression"])
                    if self.uses_model(normalized["expression"]["root"])
                    else None
                )
            extra = {
                **source_meta,
                "source_coverage": coverage,
                "query_unknown_count": unknown,
                "conflict_count": coverage["conflict_count"] if coverage else 0,
                "source_coverage_reason": None if coverage else "NO_MODEL_ATOMS",
                "coverage_summary_reason": "USE_SOURCE_COVERAGE",
            }
        return {
            **extra,
            **({"position": target, "window_start": offset} if navigation is not None else {}),
            "items": page,
            **({"page_offset": offset} if page_offset is not None else {}),
            "next_cursor": f"{signature}:{offset + limit}" if offset + limit < hit_count else None,
            "count": hit_count,
            "unknown_count": unknown,
            "query_schema_version": version,
            "label_scope": scope,
            "prediction_profile_id": data["profile_id"],
            "policy_checksum": data["policy_checksum"],
            "projection_version": projection["projection_id"],
            "catalog_revision": basis["catalog"],
            **({"asset_user_revision": initial_asset_user} if browse_filters is not None else {}),
            "taxonomy_revision": basis["taxonomy"],
            "capability_revision": basis["capability"],
            "canonical_text": normalized["canonical_text"],
            "normalized_expression": normalized["expression"],
            "resolved_refs": normalized["resolved_refs"],
            **(
                {"tag_aliases_revision": basis["tag_aliases_revision"]}
                if "tag_aliases_revision" in basis
                else {}
            ),
            "coverage_summary": None
            if version == 3
            else {
                "ready": sum(bool(data["assets"].get(a["asset_id"], {}).get("ready")) for a in allowed),
                "failed": statuses.count("FAILED"),
                "unsupported": statuses.count("UNSUPPORTED"),
                "unprocessed": statuses.count("UNPROCESSED"),
                "total": len(allowed),
                "unknown_count": unknown,
            },
        }

    def _ordered_query_assets(self, tx, context, browse_filters):
        if browse_filters is not None:
            yield from self.assets.stream_browse(tx, browse_filters.model_dump() | {"cursor": None})
            return
        yield from self.assets.stream_assets(
            tx, context["library_ids"], context["include_hidden"], context.get("sort", "imported_desc"),
        )

    def verify_result(self, tx, result):
        require(
            self.store.revision(tx) == result["catalog_revision"]
            and (
                result.get("asset_user_revision") is None
                or self.store.revision(tx, "asset_user") == result["asset_user_revision"]
            )
            and self.store.revision(tx, "taxonomy") == result["taxonomy_revision"]
            and self.store.revision(tx, "capability") == result["capability_revision"]
            and (
                "tag_aliases_revision" not in result
                or self.store.revision(tx, "tag_aliases") == result["tag_aliases_revision"]
            )
            and self.tags.sources.pointer(tx)["projection_id"] == result["projection_version"]
            and (
                result.get("source_registry_revision") is None
                or result["source_registry_revision"] == self.store.revision(tx, "source_registry")
            ),
            "QUERY_CONTEXT_CHANGED",
        )

    def resolve_scope(self, tx, version, scope, prediction_scope, needs_model):
        from pvi_core.taxonomy.multi_source_query import validate_scope

        prediction = validate_scope(version, scope, prediction_scope)
        if version != 3:
            return None, [], {}
        pointer = self.tags.sources.pointer(tx)
        current = {m["source_id"] for m in pointer["members"]}
        ids = []
        if prediction:
            ids = prediction["source_ids"] if prediction["selection"] == "FIXED_SOURCES" else sorted(current)
            for sid in ids:
                source = self.tags.sources.get(tx, sid)
                if needs_model and prediction["selection"] == "FIXED_SOURCES":
                    require(sid in current and source["state"] == "AVAILABLE", "SOURCE_SCOPE_UNAVAILABLE")
            if needs_model:
                require(pointer["source_set_id"], "SOURCE_SET_NOT_ACTIVE", status=503)
            if len(ids) == 1:
                prediction = {**prediction, "support": "ANY"}
        meta = dict(
            prediction_scope=prediction,
            resolved_source_ids=ids,
            source_set_id=pointer["source_set_id"],
            activation_revision=pointer["activation_revision"],
            source_registry_revision=self.store.revision(tx, "source_registry"),
            members=pointer["members"],
        )
        if pointer["source_set_id"]:
            definition = self.tags.sources.definition(tx, pointer["source_set_id"])
            meta["conflict_rules_checksum"] = checksum(definition["conflict_groups"])
        else:
            meta["conflict_rules_checksum"] = None
        return prediction, ids, meta

    def query_data(self, tx, version, scope, prediction_scope, needs_model=True, read_cache=None, *, paged=False):
        if read_cache is None:
            return self._query_data(tx, version, scope, prediction_scope, needs_model, paged=paged)
        # Cache lives only inside one explicit request/read transaction. Never hides later corruption.
        if read_cache.get("transaction") is not tx:
            read_cache.clear()
            read_cache["transaction"] = tx
        key = (
            "data",
            version,
            scope,
            canonical(prediction_scope),
            needs_model,
            self.store.revision(tx, "taxonomy"),
            self.store.revision(tx, "source_registry"),
        )
        if key not in read_cache:
            read_cache[key] = self._query_data(tx, version, scope, prediction_scope, needs_model)
        return read_cache[key]

    def _query_data(self, tx, version, scope, prediction_scope, needs_model=True, *, paged=False):
        from pvi_core.taxonomy.multi_source_query import prepare

        prediction, ids, meta = self.resolve_scope(tx, version, scope, prediction_scope, needs_model)
        if version == 3 and not needs_model:
            pointer = self.tags.sources.pointer(tx)
            data = self.g.compile(
                dict(
                    profile=None,
                    model=None,
                    vocabulary=None,
                    assets=[],
                    corrections=[],
                    concepts=self.g.concepts(tx),
                    prediction_revision=0,
                ),
                {},
            )
            projection = dict(
                projection_id=pointer["projection_id"], taxonomy_revision=self.store.revision(tx, "taxonomy")
            )
            # Metadata-only execution needs no model projection, even if a source is unavailable.
            return projection, prepare(data, [], prediction), meta
        projection = self.g.projection(tx, paged=paged)
        data = projection["data"]
        if version == 3:
            if projection.get("format_version") != 3:
                raise PVIError(
                    "TAG_PROJECTION_PENDING",
                    "需要显式重建来源集合投影",
                    503,
                    reason="SOURCE_SET_REBUILD_REQUIRED",
                )
            data = prepare(data, ids, prediction)
            if load := projection.get("load_assets"):
                projection["prepare_assets"] = lambda assets: prepare(load(assets), ids, prediction)
            meta["members"] = [
                {
                    **m,
                    "fingerprint": data["source_views"][m["source_id"]]["fingerprint"],
                    "policy_checksum": data["source_views"][m["source_id"]]["policy_checksum"],
                    "vocabulary_version": data["source_views"][m["source_id"]]["profile"][
                        "vocabulary_version"
                    ],
                }
                for m in meta["members"]
                if m["source_id"] in ids
            ]
        return projection, data, meta
