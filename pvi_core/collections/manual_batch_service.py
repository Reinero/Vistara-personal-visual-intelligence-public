"""Durable member mutation attempts over assets-owned fixed selections."""

from pvi_core.kernel.manual_albums import MAX_MEMBERS
from pvi_core.kernel.manual_members import KIND, validate_graph
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError, now, uid

TERMINAL = {"SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"}


class ManualMemberBatches:
    def __init__(self, store, assets, jobs, selections, albums, records, enabled):
        self.store, self.assets, self.jobs, self.selections, self.albums, self.records, self.enabled = (
            store,
            assets,
            jobs,
            selections,
            albums,
            records,
            enabled,
        )

    def graph(self, tx, identity):
        return self._load_graph(tx, identity)

    def _load_graph(self, tx, identity, *, history=None):
        """Read fresh batch records; reuse album history only inside one writer."""
        try:
            batch = self.records.batch(tx, identity)
            selection = self.selections.get(tx, batch["selection_id"])
            snapshot = self.selections.selection_snapshot(tx, batch["selection_id"])
            if history is None:
                history = self.albums.records.history(tx, batch["album_id"])
            else:
                # Member control cannot mutate album facts. Check that its SQL
                # writes preserved the already validated history and projection.
                self.albums.records.check_post_state(tx, history, None)
            attempts = self.records.attempts(tx, identity)
            for attempt in attempts:
                attempt["job"] = self.jobs.get(tx, attempt["job_id"])
            results = self.records.results(tx, identity)
            validate_graph(batch, selection, snapshot, attempts, results, history)
            return batch, selection, snapshot, attempts, results, history
        except (PVIError, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError) as exc:
            if isinstance(exc, PVIError) and exc.code == "BATCH_NOT_FOUND":
                raise
            raise PVIError("MEMBER_BATCH_CORRUPT", "相册成员批次或历史结果损坏，请恢复有效备份", 409) from exc

    @staticmethod
    def targets(snapshot):
        return [{"ordinal": n, "asset_id": i["asset_id"]} for n, i in enumerate(snapshot["items"])]

    @staticmethod
    def effective(results):
        return {r["asset_id"]: r for r in results}

    @staticmethod
    def remaining(targets, effective):
        return [
            t
            for t in targets
            if t["asset_id"] not in effective
            or (
                effective[t["asset_id"]]["outcome"] == "FAILED"
                and effective[t["asset_id"]]["reason_code"] == "ITEM_IO_ERROR"
            )
        ]

    @staticmethod
    def counts(targets, effective):
        result = {
            "total": len(targets),
            "success": 0,
            "no_change": 0,
            "skipped": 0,
            "failed": 0,
            "unprocessed": 0,
        }
        for target in targets:
            value = effective.get(target["asset_id"])
            result[value["outcome"].lower() if value else "unprocessed"] += 1
        return result

    def get(self, tx, identity):
        return self.summary(tx, self.graph(tx, identity))

    def summary(self, tx, graph):
        batch, selection, snapshot, attempts, results, history = graph
        identity = batch["batch_id"]
        latest = attempts[-1]
        job, album = latest["job"], history["album"]
        targets, effective = self.targets(snapshot), self.effective(results)
        remaining = self.remaining(targets, effective)
        capacity_ok = (
            batch["command"]["operation"] != "ADD"
            or len(set(history["members"]) | {t["asset_id"] for t in remaining}) <= MAX_MEMBERS
        )
        terminal = job["state"] in TERMINAL
        busy = self.albums.records.busy(tx, batch["album_id"])

        def action(allowed, reason):
            return {"allowed": bool(allowed), "reason_code": None if allowed else reason}

        retry_reason = (
            "CAPABILITY_DISABLED"
            if not self.enabled()
            else "ALBUM_BUSY"
            if busy
            else "ALBUM_ARCHIVED"
            if album["state"] != "ACTIVE"
            else "ALBUM_CAPACITY_EXCEEDED"
            if not capacity_ok
            else "NO_RETRYABLE_ITEMS"
        )
        return {
            "batch_id": identity,
            "revision": batch["revision"],
            "album_id": batch["album_id"],
            "album_name": album["name"],
            "selection_id": batch["selection_id"],
            "snapshot_checksum": selection["snapshot_checksum"],
            "command_checksum": batch["command_checksum"],
            "store_id": self.store.local_user(tx),
            "operation": batch["command"]["operation"],
            "album_revision_at_accept": batch["command"]["album_revision_at_accept"],
            "current_album_revision": album["revision"],
            "latest_attempt_id": latest["attempt_id"],
            "job_id": job["job_id"],
            "job_state": job["state"],
            "state": job["state"],
            "cancel_requested": bool(job["cancel_requested"]),
            "counts": self.counts(targets, effective),
            "attempt_progress": {
                "processed": sum(r["attempt_id"] == latest["attempt_id"] for r in results),
                "total": len(latest["data"]["targets"]),
            },
            "attempt_count": len(attempts),
            "created_at": batch["created_at"],
            "error": job["error"]
            or (
                {"code": "BATCH_ATTEMPT_FAILED", "message": "尝试已终止，已保存成员保持不变"}
                if job["state"] == "FAILED"
                else None
            ),
            "available_actions": {
                "cancel": action(not terminal and not job["cancel_requested"], "ATTEMPT_NOT_CANCELLABLE"),
                "retry": action(
                    terminal
                    and bool(remaining)
                    and self.enabled()
                    and not busy
                    and album["state"] == "ACTIVE"
                    and capacity_ok,
                    retry_reason,
                ),
            },
        }

    def new_attempt(self, tx, batch, targets, attempts, album_revision):
        require(targets, "NO_RETRYABLE_ITEMS")
        aid = uid()
        job = self.jobs.submit_manual_members(tx, batch["batch_id"], aid)
        data = {
            "format_version": 1,
            "attempt_id": aid,
            "batch_id": batch["batch_id"],
            "album_id": batch["album_id"],
            "album_revision_at_start": album_revision,
            "targets": targets,
        }
        self.records.attempt(
            tx, data, job["job_id"], len(attempts) + 1, attempts[-1]["attempt_id"] if attempts else None
        )

    def create(self, tx, data):
        history = self.albums.writable(
            tx, data["album_id"], data["expected_album_revision"], return_history=True
        )
        album = history["album"]
        selection = self.selections.get(tx, data["selection_id"])
        snapshot = self.selections.selection_snapshot(tx, data["selection_id"])
        require(selection["snapshot_checksum"] == data["snapshot_checksum"], "SELECTION_CHECKSUM_MISMATCH")
        require(not selection.get("usage"), "SELECTION_ALREADY_ACCEPTED")
        if snapshot["format_version"] == 2:
            require(
                data["operation"] == "REMOVE"
                and snapshot["purpose"] == "MEMBER_REMOVE"
                and snapshot["album_id"] == data["album_id"],
                "SELECTION_PURPOSE_MISMATCH",
                status=422,
            )
            require(snapshot["album_revision"] == album["revision"], "ALBUM_REVISION_CONFLICT")
        else:
            require(snapshot["format_version"] == 1, "SELECTION_PURPOSE_MISMATCH", status=422)
        if data["operation"] == "ADD":
            existing = set(history["members"])
            require(
                len(existing | {i["asset_id"] for i in snapshot["items"]}) <= MAX_MEMBERS,
                "ALBUM_CAPACITY_EXCEEDED",
            )
        command = {
            "format_version": 1,
            "operation": data["operation"],
            "album_id": data["album_id"],
            "album_revision_at_accept": album["revision"],
            "selection_id": data["selection_id"],
            "snapshot_checksum": data["snapshot_checksum"],
        }
        identity = uid()
        self.records.create(tx, identity, command)
        self.selections.claim_selection(
            tx,
            "collections.manual_members",
            identity,
            checksum(command),
            data["selection_id"],
            data["snapshot_checksum"],
            data["expected_selection_revision"],
        )
        batch = self.records.batch(tx, identity)
        self.new_attempt(tx, batch, self.targets(snapshot), [], album["revision"])
        return self.summary(tx, self._load_graph(tx, identity, history=history)) | {
            "operation_receipt": {"changed": True, "event_id": None, "original_expected_revision": None}
        }

    def control(self, tx, identity, action, data):
        if action == "retry":
            self.albums.available()
        graph = self.graph(tx, identity)
        view = self.summary(tx, graph)
        batch, _, snapshot, attempts, results, history = graph
        require(
            view["revision"] == data["expected_revision"]
            and view["latest_attempt_id"] == data["expected_attempt_id"],
            "REVISION_CONFLICT",
        )
        require(action in {"cancel", "retry"}, "VALIDATION_ERROR", status=422)
        if action == "cancel":
            require(view["available_actions"]["cancel"]["allowed"], "ATTEMPT_NOT_CANCELLABLE")
            self.jobs.cancel(tx, view["job_id"])
        else:
            require(not self.albums.records.busy(tx, view["album_id"]), "ALBUM_BUSY")
            album = history["album"]
            require(album["revision"] == data["expected_album_revision"], "ALBUM_REVISION_CONFLICT")
            require(album["state"] == "ACTIVE", "ALBUM_ARCHIVED")
            require(
                view["available_actions"]["retry"]["allowed"],
                view["available_actions"]["retry"]["reason_code"],
            )
            self.new_attempt(
                tx,
                batch,
                self.remaining(self.targets(snapshot), self.effective(results)),
                attempts,
                album["revision"],
            )
        self.records.bump(tx, identity)
        return self.summary(tx, self._load_graph(tx, identity, history=history)) | {
            "operation_receipt": {
                "changed": True,
                "event_id": None,
                "original_expected_revision": data["expected_revision"],
            }
        }

    def listing(self, tx, cursor, limit):
        ids = self.records.listing(tx)
        signature = checksum([self.store.local_user(tx), ids])
        start = self.albums.offset(cursor, signature, len(ids))
        return {
            "items": [self.get(tx, i) for i in ids[start : start + limit]],
            "next_cursor": f"{signature}:{start + limit}" if start + limit < len(ids) else None,
        }

    def items(self, tx, identity, cursor, limit):
        batch, _, snapshot, attempts, results, _ = self.graph(tx, identity)
        targets, effective = self.targets(snapshot), self.effective(results)
        signature = checksum(
            [
                identity,
                attempts[-1]["attempt_id"],
                attempts[-1]["job"]["state"],
                [(r["attempt_id"], r["asset_id"], r["outcome"]) for r in results],
            ]
        )
        start = self.albums.offset(cursor, signature, len(targets))
        values = []
        for target in targets[start : start + limit]:
            result = effective.get(target["asset_id"])
            values.append(
                target
                | {
                    "outcome": result["outcome"] if result else "UNPROCESSED",
                    "reason_code": result["reason_code"] if result else None,
                    "event_id": result["event_id"] if result else None,
                    "attempt_id": result["attempt_id"] if result else None,
                }
            )
        return {
            "batch_id": identity,
            "revision": batch["revision"],
            "items": values,
            "next_cursor": f"{signature}:{start + limit}" if start + limit < len(targets) else None,
        }

    def attempts(self, tx, identity):
        *_, attempts, results, history = self.graph(tx, identity)
        return {
            "batch_id": identity,
            "items": [
                {
                    "attempt_id": a["attempt_id"],
                    "sequence": a["sequence"],
                    "job_id": a["job_id"],
                    "job_state": a["job"]["state"],
                    "target_count": len(a["data"]["targets"]),
                    "retry_of_attempt_id": a["retry_of_attempt_id"],
                    "album_revision_at_start": a["data"]["album_revision_at_start"],
                }
                for a in attempts
            ],
        }

    def reconcile(self):
        if self.enabled():
            return
        with self.store.write() as tx:
            for row in self.records.active(tx):
                if row["cancel_requested"]:
                    continue
                self.jobs.cancel_manual_disabled(tx, row["job_id"])
                self.records.bump(tx, row["batch_id"])

    def run(self, job, stopping):
        identity, aid, jid, token = (
            job["payload"]["batch_id"],
            job["payload"]["attempt_id"],
            job["job_id"],
            job["lease_token"],
        )

        def guard(tx):
            live = self.jobs.guard(tx, jid, token)
            require(not stopping.is_set(), "WORKER_STOPPING")
            require(
                not (live["cancel_requested"] and (live["error"] or {}).get("code") == "MODULE_DISABLED"),
                "MODULE_DISABLED",
            )
            require(self.enabled(), "MODULE_DISABLED")
            require(not live["cancel_requested"], "BATCH_CANCELLED")
            require(
                live["kind"] == KIND
                and isinstance(live["payload"], dict)
                and live["payload"] == {"payload_version": 1, "batch_id": identity, "attempt_id": aid}
                and type(live["payload"]["payload_version"]) is int
                and self.records.latest_attempt_id(tx, identity) == aid,
                "MEMBER_BATCH_CORRUPT",
            )

        try:
            with self.store.read() as tx:
                guard(tx)
                batch, _, snapshot, attempts, results, history = self.graph(tx, identity)
                attempt = attempts[-1]
                require(attempt["job_id"] == jid, "MEMBER_BATCH_CORRUPT")
            anchors = {i["asset_id"]: i for i in snapshot["items"]}
            current = {r["asset_id"]: r for r in results if r["attempt_id"] == aid}
            expected_album_revision = attempt["data"]["album_revision_at_start"]
            for target in attempt["data"]["targets"]:
                if target["asset_id"] in current:
                    expected_album_revision = current[target["asset_id"]]["album_revision_after"]
                    continue
                with self.store.write() as tx:
                    guard(tx)
                    album = self.albums.records.current(tx, batch["album_id"])
                    require(
                        album["state"] == "ACTIVE"
                        and album["revision"] == expected_album_revision
                        and self.albums.records.busy(tx, batch["album_id"]) == identity,
                        "MEMBER_BATCH_CORRUPT",
                    )
                    anchor = anchors[target["asset_id"]]
                    operation = batch["command"]["operation"]
                    if operation == "ADD":
                        eligibility = self.assets.member_selection_status(tx, [anchor])[anchor["asset_id"]]
                    else:
                        asset = self.assets.annotation_availability(tx, [anchor["asset_id"]]).get(
                            anchor["asset_id"]
                        )
                        eligibility = (
                            "AVAILABLE"
                            if asset and asset["sha256"] == anchor["sha256"]
                            else "CONTENT_CHANGED"
                        )
                    outcome, reason, event = "SUCCESS", None, None
                    if eligibility != "AVAILABLE":
                        outcome, reason = "SKIPPED", eligibility
                    else:
                        try:
                            with tx.connection.begin_nested():
                                event = self.albums.records.change_member(
                                    tx, batch["album_id"], operation, anchor, identity, aid
                                )
                                if event is None:
                                    outcome = "NO_CHANGE"
                        except OSError:
                            outcome, reason, event = "FAILED", "ITEM_IO_ERROR", None
                    after = self.albums.records.current(tx, batch["album_id"])["revision"]
                    result = {
                        "format_version": 1,
                        "attempt_id": aid,
                        "batch_id": identity,
                        "album_id": batch["album_id"],
                        "asset_id": anchor["asset_id"],
                        "outcome": outcome,
                        "reason_code": reason,
                        "event_id": event["event_id"] if event else None,
                        "created_at": now(),
                        "album_revision_before": expected_album_revision,
                        "album_revision_after": after,
                    }
                    self.records.result(tx, result)
                    self.jobs.checkpoint(
                        tx,
                        jid,
                        token,
                        {
                            "stage": operation,
                            "processed": len(current) + 1,
                            "total": len(attempt["data"]["targets"]),
                        },
                    )
                    self.jobs.renew_lease(tx, jid, token)
                current[anchor["asset_id"]] = result
                expected_album_revision = after
                if len(current) % 16 == 0:
                    stopping.wait(0.002)
            with self.store.write() as tx:
                guard(tx)
                counts = self.get(tx, identity)["counts"]
                state = (
                    "SUCCEEDED"
                    if not any(counts[k] for k in ("skipped", "failed", "unprocessed"))
                    else "PARTIAL"
                    if counts["success"] + counts["no_change"]
                    else "FAILED"
                )
                self.jobs.finish(tx, jid, token, state)
                self.records.bump(tx, identity)
        except (PVIError, OSError) as exc:
            code = getattr(exc, "code", "BATCH_IO_ERROR")
            if code in {"WORKER_STOPPING", "LEASE_LOST"}:
                return
            with self.store.write() as tx:
                self.jobs.finish(
                    tx,
                    jid,
                    token,
                    "CANCELLED" if code in {"MODULE_DISABLED", "BATCH_CANCELLED"} else "FAILED",
                    {"code": code, "message": "成员尝试已停止，已保存成员保持不变"},
                )
                self.records.bump(tx, identity)
