"""B2.1: durable catalog snapshots; no user fact changes or filesystem discovery."""

import time

from pvi_core.kernel.fixed_selection import MAX_SNAPSHOT_BYTES, MAX_TARGETS, SELECTION_KIND
from pvi_core.kernel.tag_types import canonical, checksum, require
from pvi_core.kernel.types import PVIError, uid


class FixedSelections:
    def __init__(self, store, assets, jobs, records):
        self.store, self.assets, self.jobs, self.records = store, assets, jobs, records
        self.owner_validators = {}
        self.member_source = None
        self.member_context = None
        self.member_enabled = lambda: False

    def reconcile_members(self):
        if self.member_enabled():
            return
        from sqlalchemy import text

        with self.store.write() as tx:
            rows = (
                tx.connection.execute(
                    text(
                        "SELECT s.selection_id,s.job_id FROM asset_selections s JOIN jobs j USING(job_id) WHERE j.kind='assets.member_selection_prepare' AND j.state IN ('QUEUED','RUNNING') AND s.cancel_requested=0"
                    )
                )
                .mappings()
                .all()
            )
            for row in rows:
                self.records.cancel(tx, row["selection_id"])
                self.jobs.cancel_manual_disabled(tx, row["job_id"])

    def selection_snapshot(self, tx, identity):
        self.get(tx, identity)
        row = self.records.get(tx, identity)
        snapshot = self.records.snapshot(tx, row)
        require(snapshot is not None, "SELECTION_NOT_READY")
        return snapshot["data"]

    def claim_selection(
        self, tx, owner, batch_id, command_checksum, selection_id, snapshot_checksum, expected_revision
    ):
        require(owner in self.owner_validators, "SELECTION_OWNER_UNSUPPORTED")
        require(self.records.usage(tx, selection_id) is None, "SELECTION_ALREADY_ACCEPTED")
        view = self.get(tx, selection_id)
        require(view["revision"] == expected_revision, "REVISION_CONFLICT")
        require(view["state"] == "READY" and not view["cancel_requested"], "SELECTION_NOT_READY")
        require(view["snapshot_checksum"] == snapshot_checksum, "SELECTION_CHECKSUM_MISMATCH")
        if owner == "assets.organization":
            require(view["selection_schema_version"] == 1, "SELECTION_PURPOSE_MISMATCH", status=422)
        bound = self.owner_validators[owner](tx, batch_id)
        require(
            bound["selection_id"] == selection_id and bound["command_checksum"] == command_checksum,
            "SELECTION_OWNER_MISMATCH",
        )
        self.records.claim(tx, owner, batch_id, command_checksum, view)
        return self.get(tx, selection_id)

    def prepare_member(self, tx, data):
        self.context(tx, data)
        identity = uid()
        job = self.jobs.submit_member_selection(tx, identity)
        self.records.create(tx, identity, data, job["job_id"])
        return self.get(tx, identity)

    def context(self, tx, data):
        require(
            data["expected_store_id"] == self.store.local_user(tx),
            "SELECTION_STORE_CHANGED",
            "选择来自不同数据目录，不能跨目录恢复",
        )
        if data["selection_schema_version"] == 2:
            require(data["expected_catalog_revision"] == self.store.revision(tx), "SELECTION_STALE")
            require(self.member_context is not None, "CAPABILITY_DISABLED")
            self.member_context(tx, data)
            return
        require(
            data["expected_catalog_revision"] == self.store.revision(tx)
            and data["expected_asset_user_revision"] == self.store.revision(tx, "asset_user"),
            "SELECTION_STALE",
            "已入库内容或收藏备注已变化，请刷新原查询后重新选择",
        )

    def prepare(self, tx, data):
        self.context(tx, data)
        for lid in data["query"]["library_ids"]:
            require(self.assets.library(tx, lid)["enabled"], "LIBRARY_DISABLED")
        identity = uid()
        job = self.jobs.submit_selection(tx, identity)
        self.records.create(tx, identity, data, job["job_id"])
        return self.get(tx, identity)

    def get(self, tx, identity):
        row = self.records.get(tx, identity)
        require(row["input"]["expected_store_id"] == self.store.local_user(tx), "SELECTION_STORE_CHANGED")
        job = self.jobs.get(tx, row["job_id"])
        require(
            job["kind"]
            == (
                "assets.member_selection_prepare"
                if row["input"]["selection_schema_version"] == 2
                else SELECTION_KIND
            )
            and type(job["payload"].get("payload_version")) is int
            and job["payload"] == {"payload_version": 1, "selection_id": identity},
            "SELECTION_CORRUPT",
        )
        snap = self.records.snapshot(tx, row)
        cancelled = bool(row["cancel_requested"] or job["cancel_requested"])
        if snap:
            require(
                job["state"] == "SUCCEEDED"
                and job["checkpoint"].get("snapshot_checksum") == snap["checksum"],
                "SELECTION_CORRUPT",
            )
            require(
                not job["cancel_requested"]
                and all(
                    type(job["checkpoint"].get(k)) is int and job["checkpoint"][k] == snap["item_count"]
                    for k in ("processed", "total")
                ),
                "SELECTION_CORRUPT",
            )
            state = "CANCELLED" if cancelled else "READY" if snap["expires_at"] > time.time() else "EXPIRED"
        elif job["state"] in {"QUEUED", "RUNNING"}:
            state = "PREPARING"
        else:
            require(job["state"] != "SUCCEEDED", "SELECTION_CORRUPT")
            state = "CANCELLED" if cancelled or job["state"] == "CANCELLED" else "FAILED"
        usage = self.records.usage(tx, identity)
        failure = job["error"]
        if state == "FAILED" and not failure:
            failure = {
                "code": "SELECTION_PREPARATION_FAILED",
                "message": "准备任务已终止，请重新核对原查询并创建选择",
            }
        return {
            "selection_id": identity,
            "selection_schema_version": row["input"]["selection_schema_version"],
            "purpose": row["input"].get("purpose"),
            "album_id": row["input"].get("album_id"),
            "album_revision": row["input"].get("expected_album_revision"),
            "usage": usage,
            "revision": row["revision"],
            "state": state,
            "job_id": job["job_id"],
            "job_state": job["state"],
            "cancel_requested": cancelled,
            "scope": row["input"]["scope"],
            "query": row["input"].get("query"),
            "context": {
                "store_id": row["input"]["expected_store_id"],
                "catalog": row["input"]["expected_catalog_revision"],
                **(
                    {"asset_user": row["input"]["expected_asset_user_revision"]}
                    if row["input"]["selection_schema_version"] == 1
                    else {}
                ),
            },
            "input_checksum": row["input_checksum"],
            "input_identity_hash": checksum(
                {key: row["input"][key] for key in ("scope", "asset_ids", "page_cursor", "page_limit")}
            ),
            "snapshot_checksum": snap["checksum"] if snap else None,
            "item_count": snap["item_count"] if snap else None,
            "expires_at": snap["expires_at"] if snap else None,
            "created_at": row["created_at"],
            "progress": job["checkpoint"],
            "error": failure,
            "available_actions": {
                "cancel": {"allowed": state in {"PREPARING", "READY"} and not cancelled and not usage},
                "execute": {
                    "allowed": state == "READY"
                    and not usage
                    and (row["input"]["selection_schema_version"] == 1 or self.member_enabled()),
                    "reason_code": "SELECTION_ALREADY_ACCEPTED"
                    if usage
                    else "CAPABILITY_DISABLED"
                    if row["input"]["selection_schema_version"] == 2 and not self.member_enabled()
                    else None
                    if state == "READY"
                    else "SELECTION_NOT_READY",
                },
            },
        }

    def listing(self, tx, cursor, limit):
        rows = [
            r
            for r in self.records.list(tx)
            if self.records.get(tx, r["selection_id"])["input"]["selection_schema_version"] == 1
        ]
        signature = checksum(
            [self.store.local_user(tx), [(r["selection_id"], r["created_at"]) for r in rows]]
        )
        offset = self.offset(cursor, signature, len(rows))
        return {
            "items": [self.get(tx, r["selection_id"]) for r in rows[offset : offset + limit]],
            "next_cursor": f"{signature}:{offset + limit}" if offset + limit < len(rows) else None,
        }

    @staticmethod
    def offset(cursor, signature, count):
        if not cursor:
            return 0
        try:
            digest, raw = cursor.split(":")
            require(digest == signature and raw.isdigit() and int(raw) <= count, "CURSOR_STALE")
            return int(raw)
        except (ValueError, TypeError) as exc:
            raise PVIError("INVALID_CURSOR", "选择分页游标无效", 400) from exc

    def items(self, tx, identity, cursor, limit):
        self.get(tx, identity)
        row = self.records.get(tx, identity)
        snap = self.records.snapshot(tx, row)
        require(snap is not None, "SELECTION_NOT_READY")
        data = snap["data"]["items"]
        signature = checksum([identity, snap["checksum"]])
        offset = self.offset(cursor, signature, len(data))
        page = data[offset : offset + limit]
        if row["input"]["selection_schema_version"] == 2:
            availability = self.assets.annotation_availability(tx, [i["asset_id"] for i in page])
            statuses = {
                i["asset_id"]: (
                    "CONTENT_CHANGED"
                    if not availability.get(i["asset_id"])
                    or availability[i["asset_id"]]["sha256"] != i["sha256"]
                    else "HIDDEN"
                    if availability[i["asset_id"]]["hidden"]
                    else "AVAILABLE"
                    if availability[i["asset_id"]]["readable"]
                    else "FILE_UNAVAILABLE"
                )
                for i in page
            }
        else:
            statuses = self.assets.selection_status(tx, page)
        return {
            "items": [
                dict(
                    item,
                    **(
                        {"ordinal": offset + i}
                        if row["input"]["selection_schema_version"] == 1
                        else {"position": offset + i + 1}
                    ),
                    eligibility=statuses[item["asset_id"]],
                )
                for i, item in enumerate(page)
            ],
            "next_cursor": f"{signature}:{offset + limit}" if offset + limit < len(data) else None,
            "snapshot_checksum": snap["checksum"],
        }

    def cancel(self, tx, identity, expected_revision):
        row = self.get(tx, identity)
        require(not row["usage"], "SELECTION_ALREADY_ACCEPTED")
        require(row["revision"] == expected_revision, "REVISION_CONFLICT")
        if row["cancel_requested"]:
            return row
        require(row["available_actions"]["cancel"]["allowed"], "SELECTION_NOT_CANCELLABLE")
        self.records.cancel(tx, identity)
        if row["job_state"] in {"QUEUED", "RUNNING"}:
            self.jobs.cancel(tx, row["job_id"])
        return self.get(tx, identity)

    def run(self, job, stopping):
        jid, token = job["job_id"], job["lease_token"]

        def guard(tx):
            live = self.jobs.guard(tx, jid, token)
            row = self.records.get(tx, job["payload"]["selection_id"])
            require(row["job_id"] == jid, "SELECTION_CORRUPT")
            require(
                live["kind"]
                == (
                    "assets.member_selection_prepare"
                    if row["input"]["selection_schema_version"] == 2
                    else SELECTION_KIND
                )
                and live["payload"] == {"payload_version": 1, "selection_id": row["selection_id"]}
                and type(live["payload"].get("payload_version")) is int,
                "SELECTION_CORRUPT",
            )
            require(
                not (
                    live["kind"] == "assets.member_selection_prepare"
                    and live["cancel_requested"]
                    and (live["error"] or {}).get("code") == "MODULE_DISABLED"
                ),
                "MODULE_DISABLED",
            )
            require(not row["cancel_requested"] and not live["cancel_requested"], "SELECTION_CANCELLED")
            require(not stopping.is_set(), "WORKER_STOPPING")
            self.context(tx, row["input"])
            return row

        try:
            with self.store.read() as tx:
                row = guard(tx)
                require(self.records.snapshot(tx, row) is None, "SELECTION_CORRUPT")
                candidates = (
                    self.member_source(tx, row["input"])
                    if row["input"]["selection_schema_version"] == 2
                    else self.assets.freeze_selection(tx, row["input"])
                )
            require(
                0 < len(candidates) <= MAX_TARGETS,
                "SELECTION_EMPTY" if not candidates else "SELECTION_TOO_LARGE",
            )
            for offset in range(0, len(candidates), 128):
                with self.store.write() as tx:
                    guard(tx)
                    self.jobs.checkpoint(
                        tx,
                        jid,
                        token,
                        {
                            "stage": "FREEZE",
                            "processed": min(offset + 128, len(candidates)),
                            "total": len(candidates),
                        },
                    )
            stamp = time.time()
            data = {
                "format_version": 1,
                "selection_id": row["selection_id"],
                "input_checksum": row["input_checksum"],
                "query_checksum": checksum(row["input"].get("query")),
                "items": candidates,
                "ready_at": stamp,
                "expires_at": stamp + 3600,
            }
            if row["input"]["selection_schema_version"] == 2:
                data.pop("query_checksum")
                data.update(
                    format_version=2,
                    purpose="MEMBER_REMOVE",
                    album_id=row["input"]["album_id"],
                    album_revision=row["input"]["expected_album_revision"],
                )
            require(len(canonical(data).encode()) <= MAX_SNAPSHOT_BYTES, "SELECTION_TOO_LARGE", status=413)
            with self.store.write() as tx:
                current = guard(tx)
                require(current["input_checksum"] == row["input_checksum"], "SELECTION_CORRUPT")
                self.records.publish(tx, current, data)
                self.jobs.checkpoint(
                    tx,
                    jid,
                    token,
                    {
                        "stage": "FREEZE",
                        "processed": len(candidates),
                        "total": len(candidates),
                        "snapshot_checksum": checksum(data),
                    },
                )
                self.jobs.finish(tx, jid, token, "SUCCEEDED")
        except (PVIError, OSError) as exc:
            code = getattr(exc, "code", "SELECTION_PREPARATION_FAILED")
            if (
                job["kind"] == "assets.member_selection_prepare"
                and not self.member_enabled()
                and code in {"CAPABILITY_DISABLED", "SELECTION_CANCELLED"}
            ):
                code = "MODULE_DISABLED"
            if code in {"LEASE_LOST", "WORKER_STOPPING"}:
                return
            with self.store.write() as tx:
                messages = {
                    "SELECTION_STALE": "查询水位已变化，请刷新原范围后重新准备",
                    "SELECTION_PAGE_MISMATCH": "当前页ID与原查询页不一致，未生成快照",
                    "SELECTION_SCOPE_MISMATCH": "所选图片未全部通过原范围资格核验，未发布部分快照",
                    "SELECTION_TOO_LARGE": "超过10000张或快照字节上限，请缩小范围",
                    "SELECTION_EMPTY": "原范围没有可冻结的图片",
                    "SELECTION_CANCELLED": "选择准备已取消，未执行整理",
                    "CURSOR_STALE": "原查询分页已过时，请刷新后重新选择",
                    "SELECTION_CORRUPT": "选择输入或引用损坏，请恢复有效备份",
                }
                self.jobs.finish(
                    tx,
                    jid,
                    token,
                    "CANCELLED" if code in {"SELECTION_CANCELLED", "MODULE_DISABLED"} else "FAILED",
                    {"code": code, "message": messages.get(code, "固定选择未生成；请刷新原范围后重新准备")},
                )
