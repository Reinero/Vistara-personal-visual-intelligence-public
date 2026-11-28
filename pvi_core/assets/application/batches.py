"""Durable, one-shot organization batches over immutable asset selections."""

from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError, now, uid

TERMINAL = {"SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"}
KIND = "assets.organization_batch"


class OrganizationBatches:
    def __init__(self, store, assets, jobs, selections, records):
        self.store, self.assets, self.jobs, self.selections, self.records = (
            store,
            assets,
            jobs,
            selections,
            records,
        )

    def graph(self, tx, identity):
        from pvi_core.kernel.batch_organization import validate_graph

        try:
            batch = self.records.batch(tx, identity)
            selection = self.selections.get(tx, batch["selection_id"])
            usage = self.records.usage(tx, batch["selection_id"])
            row = self.selections.records.get(tx, batch["selection_id"])
            snapshot = self.selections.records.snapshot(tx, row)
            require(snapshot is not None, "ORGANIZATION_BATCH_CORRUPT")
            attempts = self.records.attempts(tx, identity)
            for attempt in attempts:
                attempt["job"] = self.jobs.get(tx, attempt["job_id"])
            results = self.records.results(tx, identity)
            validate_graph(
                batch,
                usage,
                selection,
                snapshot["data"]["items"],
                attempts,
                results,
                lambda eid: self.records.event(tx, eid),
            )
            return batch, selection, snapshot["data"]["items"], attempts, results
        except (PVIError, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError) as exc:
            if isinstance(exc, PVIError) and exc.code == "ORGANIZATION_BATCH_NOT_FOUND":
                raise
            raise PVIError(
                "ORGANIZATION_BATCH_CORRUPT", "批量整理指令、尝试或逐项结果损坏，请恢复有效备份", 409
            ) from exc

    @staticmethod
    def effective(results, mode):
        return {r["asset_id"]: r for r in results if r["mode"] == mode}

    def targets(self, items, results, mode):
        successes = self.effective(results, "APPLY")
        return [
            {
                "ordinal": i,
                "asset_id": a["asset_id"],
                "apply_event_id": None if mode == "APPLY" else successes[a["asset_id"]]["event_id"],
            }
            for i, a in enumerate(items)
            if mode == "APPLY" or successes.get(a["asset_id"], {}).get("outcome") == "SUCCESS"
        ]

    @staticmethod
    def counts(targets, effective):
        counts = {
            "total": len(targets),
            "success": 0,
            "no_change": 0,
            "skipped": 0,
            "conflict": 0,
            "failed": 0,
            "unprocessed": 0,
        }
        for target in targets:
            value = effective.get(target["asset_id"])
            counts[value["outcome"].lower() if value else "unprocessed"] += 1
        return counts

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

    def get(self, tx, identity):
        return self.summary(tx, self.graph(tx, identity))

    def summary(self, tx, graph):
        batch, selection, items, attempts, results = graph
        identity = batch["batch_id"]
        latest = attempts[-1]
        job = latest["job"]
        phase = "UNDO" if batch["undo_started"] else "APPLY"
        require(latest["mode"] == phase, "ORGANIZATION_BATCH_CORRUPT")
        apply_targets = self.targets(items, results, "APPLY")
        undo_targets = self.targets(items, results, "UNDO")
        apply_counts = self.counts(apply_targets, self.effective(results, "APPLY"))
        undo_counts = self.counts(undo_targets, self.effective(results, "UNDO"))
        targets = apply_targets if phase == "APPLY" else undo_targets
        remaining = self.remaining(targets, self.effective(results, phase))
        terminal = job["state"] in TERMINAL

        def action(allowed, reason):
            return {"allowed": bool(allowed), "reason_code": None if allowed else reason}

        return {
            "batch_id": identity,
            "revision": batch["revision"],
            "selection_id": batch["selection_id"],
            "snapshot_checksum": selection["snapshot_checksum"],
            "operation": batch["command"]["operation"],
            "favorite": batch["command"]["favorite"],
            "command_checksum": batch["command_checksum"],
            "store_id": selection["context"]["store_id"],
            "phase": phase,
            "state": job["state"],
            "latest_attempt_id": latest["attempt_id"],
            "job_id": job["job_id"],
            "job_state": job["state"],
            "cancel_requested": bool(job["cancel_requested"]),
            "counts": apply_counts if phase == "APPLY" else undo_counts,
            "apply_counts": apply_counts,
            "undo_counts": undo_counts,
            "original_target_count": len(items),
            "attempt_progress": {
                "processed": sum(r["attempt_id"] == latest["attempt_id"] for r in results),
                "total": len(latest["data"]["targets"]),
            },
            "attempt_count": len(attempts),
            "error": job["error"]
            or (
                {"code": "BATCH_ATTEMPT_FAILED", "message": "尝试已终止，可检查原范围剩余项"}
                if job["state"] == "FAILED" and remaining
                else None
            ),
            "created_at": batch["created_at"],
            "available_actions": {
                "cancel": action(not terminal and not job["cancel_requested"], "ATTEMPT_NOT_CANCELLABLE"),
                "retry": action(
                    terminal and bool(remaining), "NO_RETRYABLE_ITEMS" if terminal else "BATCH_BUSY"
                ),
                "undo": action(terminal and phase == "APPLY" and bool(undo_targets), "UNDO_NOT_AVAILABLE"),
            },
        }

    def new_attempt(self, tx, identity, mode, targets, attempts, retry_of=None):
        require(targets, "NO_RETRYABLE_ITEMS")
        aid = uid()
        job = self.jobs.submit_organization(tx, identity, aid)
        data = {
            "format_version": 1,
            "attempt_id": aid,
            "batch_id": identity,
            "mode": mode,
            "targets": targets,
        }
        ordinal = len(attempts) + 1
        self.records.attempt(tx, data, job["job_id"], ordinal, retry_of)
        return {
            "attempt_id": aid,
            "batch_id": identity,
            "ordinal": ordinal,
            "mode": mode,
            "job_id": job["job_id"],
            "retry_of_attempt_id": retry_of,
            "data": data,
            "job": job,
        }

    def create(self, tx, data):
        require(self.records.usage(tx, data["selection_id"]) is None, "SELECTION_ALREADY_ACCEPTED")
        selection = self.selections.get(tx, data["selection_id"])
        require(selection["revision"] == data["expected_selection_revision"], "REVISION_CONFLICT")
        require(selection["state"] == "READY" and not selection["cancel_requested"], "SELECTION_NOT_READY")
        require(selection["snapshot_checksum"] == data["snapshot_checksum"], "SELECTION_CHECKSUM_MISMATCH")
        row = self.selections.records.get(tx, data["selection_id"])
        snap = self.selections.records.snapshot(tx, row)
        identity = uid()
        self.records.create(tx, identity, selection, data["command"])
        self.new_attempt(tx, identity, "APPLY", self.targets(snap["data"]["items"], [], "APPLY"), [])
        return self.get(tx, identity)

    def control(self, tx, identity, action, data):
        graph = self.graph(tx, identity)
        batch, selection, items, attempts, results = graph
        view = self.summary(tx, graph)
        require(
            view["revision"] == data["expected_revision"]
            and view["latest_attempt_id"] == data["expected_attempt_id"],
            "REVISION_CONFLICT",
        )
        require(
            view["available_actions"][action]["allowed"], view["available_actions"][action]["reason_code"]
        )
        if action == "cancel":
            attempts[-1]["job"] = self.jobs.cancel(tx, view["job_id"])
        else:
            mode = "UNDO" if action == "undo" else view["phase"]
            targets = self.targets(items, results, mode)
            if action == "retry":
                targets = self.remaining(targets, self.effective(results, mode))
            new_attempt = self.new_attempt(
                tx,
                identity,
                mode,
                targets,
                attempts,
                None if action == "undo" else attempts[-1]["attempt_id"],
            )
            attempts.append(new_attempt)
        self.records.bump(tx, identity, action == "undo")
        batch["revision"] += 1
        if action == "undo":
            batch["undo_started"] = 1
        # The writer lock excludes concurrent changes. Reuse the verified graph and
        # owner-produced mutation results; the next independent read revalidates all rows.
        return self.summary(tx, graph)

    def listing(self, tx, cursor, limit):
        ids = self.records.listing(tx)
        signature = checksum([self.store.local_user(tx), ids])
        offset = self.selections.offset(cursor, signature, len(ids))
        return {
            "items": [self.get(tx, i) for i in ids[offset : offset + limit]],
            "next_cursor": f"{signature}:{offset + limit}" if offset + limit < len(ids) else None,
        }

    def items(self, tx, identity, phase, cursor, limit):
        batch, selection, items, attempts, results = self.graph(tx, identity)
        targets = self.targets(items, results, phase)
        effective = self.effective(results, phase)
        signature = checksum(
            [identity, phase, [(r["attempt_id"], r["asset_id"], r["outcome"]) for r in results]]
        )
        offset = self.selections.offset(cursor, signature, len(targets))
        values = []
        for t in targets[offset : offset + limit]:
            r = effective.get(t["asset_id"])
            values.append(
                {
                    "asset_id": t["asset_id"],
                    "ordinal": t["ordinal"],
                    "outcome": r["outcome"] if r else "UNPROCESSED",
                    "reason_code": r["reason_code"] if r else None,
                    "event_id": r["event_id"] if r else None,
                    "attempt_id": r["attempt_id"] if r else None,
                }
            )
        return {
            "items": values,
            "next_cursor": f"{signature}:{offset + limit}" if offset + limit < len(targets) else None,
            "batch_id": identity,
            "phase": phase,
            "revision": batch["revision"],
        }

    def attempts(self, tx, identity):
        *_, attempts, results = self.graph(tx, identity)
        return {
            "batch_id": identity,
            "items": [
                {
                    "attempt_id": a["attempt_id"],
                    "ordinal": a["ordinal"],
                    "mode": a["mode"],
                    "job_id": a["job_id"],
                    "job_state": a["job"]["state"],
                    "target_count": len(a["data"]["targets"]),
                    "retry_of_attempt_id": a["retry_of_attempt_id"],
                }
                for a in attempts
            ],
        }

    def run(self, job, stopping):
        identity = job["payload"]["batch_id"]
        aid = job["payload"]["attempt_id"]
        jid = job["job_id"]
        token = job["lease_token"]

        def guard(tx):
            live = self.jobs.guard(tx, jid, token)
            require(not stopping.is_set(), "WORKER_STOPPING")
            require(not live["cancel_requested"], "BATCH_CANCELLED")
            require(
                live["kind"] == KIND
                and type(live["payload"].get("payload_version")) is int
                and live["payload"] == {"payload_version": 1, "batch_id": identity, "attempt_id": aid},
                "ORGANIZATION_BATCH_CORRUPT",
            )
            require(self.records.latest_attempt_id(tx, identity) == aid, "ORGANIZATION_BATCH_CORRUPT")

        try:
            with self.store.read() as tx:
                guard(tx)
                batch, selection, items, attempts, results = self.graph(tx, identity)
                attempt = attempts[-1]
                require(attempt["job_id"] == jid, "ORGANIZATION_BATCH_CORRUPT")
            anchors = {i["asset_id"]: i for i in items}
            completed = {r["asset_id"] for r in results if r["attempt_id"] == aid}
            for target in attempt["data"]["targets"]:
                with self.store.write() as tx:
                    guard(tx)
                    if target["asset_id"] in completed:
                        continue
                    anchor = anchors[target["asset_id"]]
                    old = self.assets.organization(tx, target["asset_id"])
                    eligibility = self.assets.organization_selection_status(tx, [anchor])[target["asset_id"]]
                    outcome, reason, event = "SUCCESS", None, None
                    if eligibility not in {"AVAILABLE", "ORGANIZATION_CHANGED"}:
                        outcome, reason = "SKIPPED", eligibility
                    elif attempt["mode"] == "UNDO" and old["event_id"] != target["apply_event_id"]:
                        outcome, reason = "CONFLICT", "UNDO_CONFLICT"
                    elif attempt["mode"] == "APPLY" and (
                        old["revision"] != anchor["organization_revision"]
                        or old["event_id"] != anchor["organization_event_id"]
                    ):
                        outcome, reason = "CONFLICT", "REVISION_CONFLICT"
                    else:
                        try:
                            with tx.connection.begin_nested():
                                if attempt["mode"] == "UNDO":
                                    event = self.assets.organize(
                                        tx,
                                        target["asset_id"],
                                        expected=old["revision"],
                                        undo_event=target["apply_event_id"],
                                    )
                                else:
                                    command = batch["command"]
                                    favorite = (
                                        command["favorite"]
                                        if command["operation"] == "SET_FAVORITE"
                                        else old["favorite"]
                                    )
                                    note = (
                                        old["note"]
                                        if command["operation"] == "SET_FAVORITE"
                                        else command["note"]
                                        if command["operation"] == "REPLACE_NOTE"
                                        else ""
                                    )
                                    if favorite == old["favorite"] and note == old["note"]:
                                        outcome = "NO_CHANGE"
                                    else:
                                        event = self.assets.organize(
                                            tx,
                                            target["asset_id"],
                                            expected=old["revision"],
                                            favorite=favorite,
                                            note=note,
                                        )
                        except OSError:
                            outcome, reason, event = "FAILED", "ITEM_IO_ERROR", None
                    result = {
                        "format_version": 1,
                        "attempt_id": aid,
                        "batch_id": identity,
                        "asset_id": target["asset_id"],
                        "mode": attempt["mode"],
                        "outcome": outcome,
                        "reason_code": reason,
                        "event_id": event["event_id"] if event else None,
                        "created_at": now(),
                    }
                    self.records.item(tx, result)
                    self.jobs.checkpoint(
                        tx,
                        jid,
                        token,
                        {
                            "stage": attempt["mode"],
                            "processed": 1 + len(completed),
                            "total": len(attempt["data"]["targets"]),
                        },
                    )
                    # Renew inside the same writer transaction: a separate heartbeat
                    # can be starved by sustained small SQLite write transactions.
                    self.jobs.renew_lease(tx, jid, token)
                completed.add(target["asset_id"])
                # Give waiting API control writes and the heartbeat a usable lock window.
                if len(completed) % 16 == 0:
                    stopping.wait(0.002)
            with self.store.write() as tx:
                guard(tx)
                counts = self.get(tx, identity)["counts"]
                state = (
                    "SUCCEEDED"
                    if not any(counts[k] for k in ("skipped", "conflict", "failed", "unprocessed"))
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
                    "CANCELLED" if code == "BATCH_CANCELLED" else "FAILED",
                    {"code": code, "message": "尝试已停止，已保存项目保留；请检查固定范围结果"},
                )
                self.records.bump(tx, identity)
