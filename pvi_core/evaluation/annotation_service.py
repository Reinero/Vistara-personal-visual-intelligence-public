import base64
import io
import json
import random

from pvi_core.evaluation.annotation import digest
from pvi_core.kernel.types import PVIError, now, uid


def require(condition, code="PROJECT_STATE_CONFLICT", message="操作状态已变化，请刷新后重试", status=409):
    if not condition:
        raise PVIError(code, message, status)


class Annotations:
    def __init__(self, store, repo, assets, jobs, enabled=True, templates=None):
        self.store, self.repo, self.assets, self.jobs = store, repo, assets, jobs
        self.enabled, self.templates = enabled, templates or {}
        self.on_prepared = None
        self.on_report_available = None
        self.on_development_queries = None
        self.on_template_check = None

    def available(self):
        require(self.enabled, "CAPABILITY_DISABLED", "标注功能未启用", 503)

    def one(self, tx, table, **filters):
        rows = self.repo.rows(tx, table, **filters)
        require(bool(rows), "NOT_FOUND", "记录不存在", 404)
        return rows[0]

    def base(self, tx, pid):
        self.available()
        p = self.one(tx, "projects", project_id=pid)
        require(p["purpose"] == "DEVELOPMENT", "NOT_FOUND", "项目不存在", 404)
        if p["state"] == "PREPARING" and p["job_id"]:
            job = self.jobs.get(tx, p["job_id"])
            if job["state"] in {"FAILED", "CANCELLED"}:
                p["state"] = "PREPARE_FAILED"
        return p

    def editable(self, tx, pid, states=("DRAFT", "ACTIVE", "COMPLETED")):
        p = self.base(tx, pid)
        require(p["state"] in states)
        return p

    def bump(self, tx, pid, project=False):
        p = self.one(tx, "projects", project_id=pid)
        self.repo.update(
            tx,
            "projects",
            {"project_id": pid},
            {
                "annotation_revision": p["annotation_revision"] + 1,
                "revision": p["revision"] + int(project),
                "updated_at": now(),
            },
        )

    def queries(self, tx, pid):
        self.base(tx, pid)
        return sorted(self.repo.rows(tx, "queries", project_id=pid, retired=0), key=lambda q: q["ordinal"])

    def pool(self, tx, pid):
        return self.repo.rows(tx, "project_assets", project_id=pid)

    def rows(self, tx, pid):
        pool = self.pool(tx, pid)
        allowed = self.assets.annotation_availability(tx, [a["asset_id"] for a in pool])
        expected = {a["asset_id"]: a["asset_sha256"] for a in pool}
        rows = self.repo.item_rows(tx, pid)
        for row in rows:
            a = allowed.get(row["asset_id"], {})
            row["availability"] = (
                "AVAILABLE"
                if a.get("readable")
                and not a.get("hidden", True)
                and a.get("sha256") == expected[row["asset_id"]]
                else "ASSET_NOT_AVAILABLE"
            )
            row.update(width=a.get("width"), height=a.get("height"), format=a.get("format"))
            row["state"] = (
                "GRADED"
                if row["decision"] == "GRADE"
                else "SKIPPED"
                if row["decision"] == "SKIP"
                else "UNJUDGED"
            )
        return rows

    def project(self, tx, pid):
        p = self.base(tx, pid)
        p["prepare_error"] = self.jobs.get(tx, p["job_id"])["error"] if p["job_id"] else None
        queries = self.queries(tx, pid)
        rows = [r for r in self.rows(tx, pid) if r["review_status"] == "ACCEPTED"]
        p["query_set_hash"] = digest(
            [
                {
                    k: q[k]
                    for k in ("query_version", "text", "review_status", "language", "category", "intent_id")
                }
                for q in queries
            ]
        )
        p["progress"] = {
            "total": len(rows),
            "graded": sum(r["state"] == "GRADED" for r in rows),
            "skipped": sum(r["state"] == "SKIPPED" for r in rows),
            "unjudged": sum(r["state"] == "UNJUDGED" for r in rows),
            "blocked": sum(r["availability"] != "AVAILABLE" for r in rows),
        }
        p["query_counts"] = {
            state: sum(q["review_status"] == state for q in queries)
            for state in ("PENDING", "ACCEPTED", "REJECTED")
        }
        p["pool_count"] = len(self.pool(tx, pid))
        p["open_issues"] = len(self.repo.rows(tx, "issues", project_id=pid, state="OPEN"))
        p["available_actions"] = {
            "activate": p["state"] == "DRAFT"
            and not p["query_counts"]["PENDING"]
            and bool(p["query_counts"]["ACCEPTED"]),
            "annotate": p["state"] in {"DRAFT", "ACTIVE", "COMPLETED"},
            "report": self.on_report_available(tx, pid) if self.on_report_available else False,
        }
        p["available_actions"] = {
            key: {
                "allowed": value,
                "reason_code": None
                if value
                else "NOT_IMPLEMENTED"
                if key == "report"
                else "QUERY_NOT_REVIEWED"
                if key == "activate" and p["state"] == "DRAFT"
                else "PROJECT_STATE_CONFLICT",
            }
            for key, value in p["available_actions"].items()
        }
        p.pop("source_json")
        return p

    def page(self, rows, cursor=None, limit=50, binding=None):
        offset = 0
        if cursor:
            try:
                value = json.loads(base64.urlsafe_b64decode(cursor))
                require(value["binding"] == binding, "CURSOR_STALE", "列表已更新，请刷新")
                offset = value["offset"]
                require(type(offset) is int and offset >= 0, "INVALID_CURSOR", "无效游标", 400)
            except (ValueError, KeyError, TypeError):
                raise PVIError("INVALID_CURSOR", "无效游标", 400) from None
        return {
            "items": rows[offset : offset + limit],
            "next_cursor": base64.urlsafe_b64encode(
                json.dumps({"offset": offset + limit, "binding": binding}).encode()
            ).decode()
            if offset + limit < len(rows)
            else None,
        }

    def list_projects(self, tx, cursor=None, limit=50, state=None):
        self.available()
        rows = sorted(
            self.repo.rows(tx, "projects", purpose="DEVELOPMENT"),
            key=lambda p: (p["created_at"], p["project_id"]),
            reverse=True,
        )
        rows = [self.project(tx, p["project_id"]) for p in rows]
        return self.page([p for p in rows if not state or p["state"] == state], cursor, limit, state)

    def templates_list(self):
        self.available()
        return [
            {
                "template_id": key,
                "template_version": v["version"],
                "name": v.get("name", key),
                "asset_count": len(v["assets"]),
                "query_count": len(v["queries"]),
            }
            for key, v in self.templates.items()
            if all(q.get("split", "development") == "development" for q in v["queries"])
            and (not self.on_template_check or self.on_template_check(v["queries"]))
        ]

    def create(self, tx, name, source, purpose="DEVELOPMENT", captured=None):
        self.available()
        require(purpose == "DEVELOPMENT", "TEST_ANNOTATION_NOT_IMPLEMENTED", "封存标注尚未交付", 503)
        queries = []
        if captured:
            pool, queries = captured
        elif source.get("template_id"):
            template = self.templates.get(source["template_id"])
            require(
                template and template["version"] == source["template_version"],
                "TEMPLATE_NOT_AVAILABLE",
                "基准模板不可用",
            )
            pool = template["assets"]
            queries = template["queries"]
            require(
                all(q.get("split", "development") == "development" for q in queries),
                "TEST_ANNOTATION_NOT_IMPLEMENTED",
                "模板含封存查询",
                503,
            )
        else:
            require(bool(source.get("library_ids")), "VALIDATION_ERROR", "请选择图库", 422)
            pool = []
            cursor = None
            while True:
                page = self.assets.list_assets(tx, source["library_ids"], False, "imported_asc", cursor, 200)
                pool.extend(page["items"])
                cursor = page["next_cursor"]
                if not cursor:
                    break
            require(bool(pool), "EMPTY_LIBRARY", "没有可用静态图片")
            info = self.assets.annotation_availability(tx, [a["asset_id"] for a in pool])
            pool = [{"asset_id": a["asset_id"], "sha256": info[a["asset_id"]]["sha256"]} for a in pool]
            count = source["count"]
            require(
                len(pool) >= count or source["accept_small_pool"],
                "INSUFFICIENT_ASSETS",
                f"仅有 {len(pool)} 张，需明确接受小池",
            )
            pool = random.Random(42).sample(sorted(pool, key=lambda a: a["sha256"]), min(count, len(pool)))
        require(
            0 < len(pool) <= 500 and len({a["asset_id"] for a in pool}) == len(pool),
            "INVALID_POOL",
            "图片池无效",
            422,
        )
        allowed = self.assets.annotation_availability(tx, [a["asset_id"] for a in pool])
        for a in pool:
            require(
                a["asset_id"] in allowed
                and allowed[a["asset_id"]]["sha256"] == a["sha256"]
                and allowed[a["asset_id"]]["readable"]
                and not allowed[a["asset_id"]]["hidden"],
                "ASSET_NOT_AVAILABLE",
                "图片身份或可用性已变化",
            )
        if self.on_development_queries:
            self.on_development_queries(tx, queries)
        pid = uid()
        stamp = now()
        self.repo.insert(
            tx,
            "projects",
            {
                "project_id": pid,
                "name": name,
                "purpose": purpose,
                "state": "PREPARING",
                "source_json": json.dumps({"source": source, "queries": queries}),
                "source_catalog_revision": self.store.revision(tx),
                "pool_hash": digest(pool),
                "protocol_version": "full-pool-0-1-2-v1",
                "query_set_hash": digest([]),
                "created_at": stamp,
                "updated_at": stamp,
            },
        )
        for n, a in enumerate(pool):
            self.repo.insert(
                tx,
                "project_assets",
                {"project_id": pid, "asset_id": a["asset_id"], "asset_sha256": a["sha256"], "ordinal": n},
            )
        return self.queue(tx, pid)

    def clone(self, tx, pid, data):
        p = self.base(tx, pid)
        require(p["revision"] == data["expected_revision"], "ANNOTATION_REVISION_CONFLICT")
        require(p["state"] not in {"PREPARING", "PREPARE_FAILED"})
        pool = [{"asset_id": r["asset_id"], "sha256": r["asset_sha256"]} for r in self.pool(tx, pid)]
        return self.create(tx, data["name"], {"cloned_from": pid}, captured=(pool, self.queries(tx, pid)))

    def queue(self, tx, pid):
        job = self.jobs.submit_annotation(tx, pid)
        self.repo.update(tx, "projects", {"project_id": pid}, {"state": "PREPARING", "job_id": job["job_id"]})
        return {"project_id": pid, "job_id": job["job_id"], "status_url": f"/api/jobs/{job['job_id']}"}

    def prepare(self, job, stopping):
        pid = job["payload"]["project_id"]
        with self.store.read() as tx:
            p = self.base(tx, pid)
            pool = self.pool(tx, pid)
        for index, a in enumerate(pool):
            with self.store.read() as tx:
                state = self.jobs.guard(tx, job["job_id"], job["lease_token"])
            if stopping.is_set() or state["cancel_requested"]:
                with self.store.write() as tx:
                    self.repo.update(tx, "projects", {"project_id": pid}, {"state": "PREPARE_FAILED"})
                    self.jobs.finish(tx, job["job_id"], job["lease_token"], "CANCELLED")
                return
            from PIL import Image

            raw = self.assets.thumbnail(a["asset_id"])
            try:
                with Image.open(io.BytesIO(raw)) as preview:
                    preview.verify()
            except (OSError, ValueError) as exc:
                raise PVIError("THUMBNAIL_INVALID", "缩略图损坏，请重新扫描后重试", 409) from exc
            if (index + 1) % 20 == 0 or index + 1 == len(pool):
                with self.store.write() as tx:
                    self.jobs.checkpoint(
                        tx,
                        job["job_id"],
                        job["lease_token"],
                        {"processed": index + 1, "succeeded": index + 1, "total": len(pool)},
                    )
        with self.store.write() as tx:
            state = self.jobs.guard(tx, job["job_id"], job["lease_token"])
            if stopping.is_set() or state["cancel_requested"]:
                self.repo.update(tx, "projects", {"project_id": pid}, {"state": "PREPARE_FAILED"})
                self.jobs.finish(tx, job["job_id"], job["lease_token"], "CANCELLED")
                return
            require(self.base(tx, pid)["state"] == "PREPARING")
            info = self.assets.annotation_availability(tx, [a["asset_id"] for a in pool])
            require(
                all(
                    info.get(a["asset_id"], {}).get("readable")
                    and not info[a["asset_id"]]["hidden"]
                    and info[a["asset_id"]]["sha256"] == a["asset_sha256"]
                    for a in pool
                ),
                "ASSET_NOT_AVAILABLE",
                "准备期间图片不可用",
            )
            for q in json.loads(p["source_json"])["queries"]:
                self.add_query(
                    tx,
                    pid,
                    {
                        "text": q["text"],
                        "language": q["language"],
                        "category": q.get("category", "OTHER"),
                        "intent_id": str(q["intent_id"]),
                    },
                    preparing=True,
                )
            self.repo.update(tx, "projects", {"project_id": pid}, {"state": "DRAFT"})
            if self.on_prepared:
                self.on_prepared(tx, pid)
            self.bump(tx, pid, True)
            self.jobs.finish(tx, job["job_id"], job["lease_token"], "SUCCEEDED")

    def add_query(self, tx, pid, data, preparing=False, previous=None):
        self.editable(tx, pid, ("PREPARING",) if preparing else ("DRAFT",))
        if self.on_development_queries:
            self.on_development_queries(tx, [data])
        queries = self.queries(tx, pid)
        require(len(queries) < 50 or previous, "QUERY_LIMIT", "每项目最多 50 条查询", 422)
        if previous:
            self.repo.update(tx, "queries", {"query_version": previous["query_version"]}, {"retired": 1})
        qid = uid()
        ordinal = previous["ordinal"] if previous else len(queries)
        self.repo.insert(
            tx,
            "queries",
            {
                "query_version": qid,
                "logical_query_id": previous["logical_query_id"] if previous else uid(),
                "project_id": pid,
                "intent_id": data["intent_id"],
                "language": data["language"],
                "category": data["category"],
                "text": data["text"],
                "supersedes_version": previous["query_version"] if previous else None,
                "ordinal": ordinal,
            },
        )
        for a in self.pool(tx, pid):
            self.repo.insert(
                tx,
                "items",
                {
                    "item_id": uid(),
                    "project_id": pid,
                    "query_version": qid,
                    "asset_id": a["asset_id"],
                    "ordinal": a["ordinal"],
                },
            )
        self.bump(tx, pid, True)
        self.store.audit(tx, "annotation.query", qid, {"project_id": pid})
        return self.one(tx, "queries", query_version=qid)

    def review_query(self, tx, pid, qid, data, revise=False):
        self.editable(tx, pid, ("DRAFT",))
        q = self.one(tx, "queries", project_id=pid, query_version=qid, retired=0)
        require(q["revision"] == data["expected_query_revision"], "ANNOTATION_REVISION_CONFLICT")
        if revise:
            return self.add_query(tx, pid, data, previous=q)
        self.repo.update(
            tx,
            "queries",
            {"query_version": qid},
            {
                "review_status": "ACCEPTED" if data["decision"] == "ACCEPT" else "REJECTED",
                "revision": q["revision"] + 1,
            },
        )
        self.bump(tx, pid, True)
        self.store.audit(
            tx, "annotation.query.review", qid, {"decision": data["decision"], "note": data.get("note", "")}
        )
        return self.one(tx, "queries", query_version=qid)

    def transition(self, tx, pid, action, data):
        p = self.base(tx, pid)
        require(p["revision"] == data["expected_revision"], "ANNOTATION_REVISION_CONFLICT")
        if action == "retry-prepare":
            require(p["state"] == "PREPARE_FAILED")
            self.bump(tx, pid, True)
            return self.queue(tx, pid)
        if action == "activate":
            require(p["state"] == "DRAFT")
            view = self.project(tx, pid)
            require(
                view["available_actions"]["activate"]["allowed"],
                "QUERY_NOT_REVIEWED",
                "请审核全部查询并至少接受一条",
            )
            require(
                all(data[k] == view[k] for k in ("pool_hash", "query_set_hash", "protocol_version")),
                "ANNOTATION_REVISION_CONFLICT",
            )
            require(not view["progress"]["blocked"], "ASSET_NOT_AVAILABLE")
            self.repo.update(
                tx,
                "projects",
                {"project_id": pid},
                {"state": "ACTIVE", "query_set_hash": view["query_set_hash"]},
            )
        elif action == "archive":
            require(p["state"] in {"DRAFT", "ACTIVE", "COMPLETED", "PREPARE_FAILED"})
            self.repo.update(
                tx, "projects", {"project_id": pid}, {"state": "ARCHIVED", "previous_state": p["state"]}
            )
        elif action == "restore":
            require(p["state"] == "ARCHIVED")
            self.repo.update(tx, "projects", {"project_id": pid}, {"state": p["previous_state"]})
        self.bump(tx, pid, True)
        self.recompute(tx, pid)
        self.store.audit(tx, "annotation.project." + action, pid, {})
        return self.project(tx, pid)

    def recompute(self, tx, pid):
        p = self.project(tx, pid)
        g = p["progress"]
        if p["state"] in {"ACTIVE", "COMPLETED"}:
            state = "COMPLETED" if g["total"] and g["graded"] == g["total"] else "ACTIVE"
            if state != p["state"]:
                self.repo.update(tx, "projects", {"project_id": pid}, {"state": state})
                self.bump(tx, pid, True)

    def item(self, tx, pid, iid):
        self.base(tx, pid)
        row = next((r for r in self.rows(tx, pid) if r["item_id"] == iid), None)
        require(row is not None, "NOT_FOUND", "标注项不存在或已被新查询替代", 404)
        return row

    def items(self, tx, pid, query_version=None, state=None, cursor=None, limit=50):
        p = self.base(tx, pid)
        rows = [
            r
            for r in self.rows(tx, pid)
            if (not query_version or r["query_version"] == query_version)
            and (not state or r["state"] == state)
        ]
        return self.page(rows, cursor, limit, [pid, query_version, state, p["annotation_revision"]])

    def judge(self, tx, pid, iid, data, kind=None, target=None):
        self.editable(tx, pid)
        item = self.item(tx, pid, iid)
        require(item["review_status"] == "ACCEPTED", "QUERY_NOT_REVIEWED", "请先审核查询")
        require(
            item["revision"] == data["expected_item_revision"],
            "ANNOTATION_REVISION_CONFLICT",
            "此项已改变，请重新查看",
        )
        current = item["current_effective_event_id"]
        require(
            (not current and not kind) or (kind and current == target),
            "ANNOTATION_REVISION_CONFLICT",
            "请针对当前有效判断修正或撤销",
        )
        previous = current
        if kind == "RETRACT":
            previous = self.one(tx, "events", event_id=current)["previous_effective_event_id"]
            decision = grade = reason = preview = None
        else:
            decision = data["decision"]
            grade = data.get("grade")
            reason = data.get("skip_reason")
            preview = data["preview_kind"]
            require(
                decision != "GRADE" or item["availability"] == "AVAILABLE",
                "ASSET_NOT_AVAILABLE",
                "图片当前不可用，请跳过或重试",
            )
            if decision == "GRADE":
                expected = self.one(tx, "project_assets", project_id=pid, asset_id=item["asset_id"])
                require(
                    data.get("_verified_preview")
                    == {"asset_id": item["asset_id"], "sha256": expected["asset_sha256"], "kind": preview},
                    "PREVIEW_NOT_AVAILABLE",
                    "请重新核验预览后评分",
                )
        eid = uid()
        seq = self.store.audit(tx, "annotation.judgment", iid, {"kind": kind or decision, "event_id": eid})
        self.repo.insert(
            tx,
            "events",
            {
                "event_id": eid,
                "item_id": iid,
                "event_seq": seq,
                "local_user_id": self.store.local_user(tx),
                "kind": kind or decision,
                "decision": decision,
                "grade": grade,
                "skip_reason": reason,
                "preview_kind": preview,
                "target_event_id": target,
                "previous_effective_event_id": previous,
                "created_at": now(),
            },
        )
        effective = previous if kind == "RETRACT" else eid
        self.repo.update(
            tx,
            "items",
            {"item_id": iid},
            {"last_event_id": eid, "current_effective_event_id": effective, "revision": item["revision"] + 1},
        )
        self.bump(tx, pid)
        self.recompute(tx, pid)
        if data.get("view_session_id"):
            self.position(
                tx, pid, {"item_id": iid, "view_session_id": data["view_session_id"]}, automatic=True
            )
        rows = self.rows(tx, pid)
        pending = [
            r for r in rows if r["query_version"] == item["query_version"] and r["state"] == "UNJUDGED"
        ]
        following = next(
            (r for r in pending if r["ordinal"] > item["ordinal"]), pending[0] if pending else None
        )
        p = self.project(tx, pid)
        return {
            "event_id": eid,
            "item": self.item(tx, pid, iid),
            "item_revision": item["revision"] + 1,
            "annotation_revision": p["annotation_revision"],
            "progress": p["progress"],
            "next_item_id": following["item_id"] if following else None,
        }

    def event_action(self, tx, pid, eid, data, kind):
        event = self.one(tx, "events", event_id=eid)
        self.one(tx, "items", project_id=pid, item_id=event["item_id"])
        return self.judge(tx, pid, event["item_id"], data, kind, eid)

    def verify_preview(self, pid, data, iid=None, eid=None):
        if data["decision"] != "GRADE":
            return None
        with self.store.read() as tx:
            self.editable(tx, pid)
            if eid:
                iid = self.one(tx, "events", event_id=eid)["item_id"]
            item = self.item(tx, pid, iid)
            require(item["revision"] == data["expected_item_revision"], "ANNOTATION_REVISION_CONFLICT")
            require(item["review_status"] == "ACCEPTED", "QUERY_NOT_REVIEWED")
            require(item["availability"] == "AVAILABLE", "ASSET_NOT_AVAILABLE")
        # File validation can invalidate assets. It MUST precede the annotation write transaction.
        return self.assets.verify_annotation_preview(item["asset_id"], data["preview_kind"])

    def history(self, tx, pid, iid):
        self.base(tx, pid)
        self.one(tx, "items", project_id=pid, item_id=iid)
        return sorted(self.repo.rows(tx, "events", item_id=iid), key=lambda e: e["event_seq"], reverse=True)

    def position(self, tx, pid, data, automatic=False):
        self.editable(tx, pid)
        self.item(tx, pid, data["item_id"])
        filters = {
            "local_user_id": self.store.local_user(tx),
            "project_id": pid,
            "view_session_id": data["view_session_id"],
        }
        old = self.repo.rows(tx, "positions", **filters)
        revision = old[0]["revision"] if old else 0
        require(
            automatic or revision == data["expected_position_revision"],
            "ANNOTATION_REVISION_CONFLICT",
            "定位在另一个标签页发生变化",
        )
        values = {"item_id": data["item_id"], "revision": revision + 1, "updated_at": now()}
        if old:
            self.repo.update(tx, "positions", filters, values)
        else:
            self.repo.insert(tx, "positions", {**filters, **values})
        return {**filters, **values}

    def get_position(self, tx, pid, session=None):
        self.base(tx, pid)
        rows = self.repo.rows(
            tx,
            "positions",
            local_user_id=self.store.local_user(tx),
            project_id=pid,
            **({"view_session_id": session} if session else {}),
        )
        return max(rows, key=lambda r: r["updated_at"]) if rows else None

    def issues(self, tx, pid):
        self.base(tx, pid)
        rows = sorted(
            self.repo.rows(tx, "issues", project_id=pid), key=lambda r: r["created_at"], reverse=True
        )
        for r in rows:
            r["comments"] = self.repo.rows(tx, "issue_comments", issue_id=r["issue_id"])
        return rows

    def issue_history(self, tx, pid, iid):
        self.base(tx, pid)
        self.one(tx, "issues", project_id=pid, issue_id=iid)
        return self.store.audit_history(tx, iid, ["annotation.issue", "annotation.issue.review"])

    def issue(self, tx, pid, data):
        self.editable(tx, pid)
        require(
            not self.repo.rows(tx, "issues", issue_id=data["issue_id"]),
            "ANNOTATION_REVISION_CONFLICT",
            "此问题 ID 已保存，请查看后补充说明",
        )
        if data.get("query_version"):
            self.one(tx, "queries", project_id=pid, query_version=data["query_version"])
        if data.get("asset_id"):
            self.one(tx, "project_assets", project_id=pid, asset_id=data["asset_id"])
        skipped = None
        if data.get("skip"):
            item = self.item(tx, pid, data["skip"]["item_id"])
            require(
                not data.get("query_version") or data["query_version"] == item["query_version"],
                "ANNOTATION_REVISION_CONFLICT",
            )
            require(
                not data.get("asset_id") or data["asset_id"] == item["asset_id"],
                "ANNOTATION_REVISION_CONFLICT",
            )
            skipped = self.judge(
                tx,
                pid,
                item["item_id"],
                {**data["skip"], "decision": "SKIP", "skip_reason": "QUERY_PROBLEM", "preview_kind": "NONE"},
            )
        values = {k: data.get(k) for k in ("issue_id", "type", "description", "query_version", "asset_id")}
        self.repo.insert(
            tx,
            "issues",
            {
                **values,
                "project_id": pid,
                "item_id": data["skip"]["item_id"] if data.get("skip") else None,
                "created_at": now(),
            },
        )
        self.bump(tx, pid)
        self.store.audit(
            tx,
            "annotation.issue",
            data["issue_id"],
            {
                "action": "CREATE",
                "type": data["type"],
                "description": data["description"],
                "state": "OPEN",
                "revision": 1,
            },
        )
        return {"issue": self.one(tx, "issues", issue_id=data["issue_id"]), "judgment": skipped}

    def issue_action(self, tx, pid, iid, data, comment=False):
        self.editable(tx, pid)
        row = self.one(tx, "issues", project_id=pid, issue_id=iid)
        require(row["revision"] == data["expected_issue_revision"], "ANNOTATION_REVISION_CONFLICT")
        values = {"revision": row["revision"] + 1}
        if comment:
            self.repo.insert(
                tx,
                "issue_comments",
                {"comment_id": uid(), "issue_id": iid, "text": data["text"], "created_at": now()},
            )
        else:
            values.update(
                state={"RESOLVE": "RESOLVED", "DISMISS": "DISMISSED", "REOPEN": "OPEN"}[data["action"]],
                resolution=data["resolution"],
            )
            semantic = row["type"] in {"QUERY_AMBIGUOUS", "TRANSLATION_MISMATCH", "QUERY_NOT_USEFUL"}
            require(
                semantic or data.get("query_resolution") is None,
                "VALIDATION_ERROR",
                "此问题不属于查询语义问题",
                422,
            )
            values["query_resolution"] = data.get("query_resolution") if data["action"] != "REOPEN" else None
        self.repo.update(tx, "issues", {"issue_id": iid}, values)
        self.bump(tx, pid)
        self.store.audit(
            tx,
            "annotation.issue.review",
            iid,
            {
                "action": "COMMENT" if comment else data["action"],
                "previous_state": row["state"],
                "previous_revision": row["revision"],
                "revision": row["revision"] + 1,
                **(
                    {"text": data["text"]}
                    if comment
                    else {
                        "state": values["state"],
                        "resolution": data["resolution"],
                        "query_resolution": values.get("query_resolution"),
                        "previous_resolution": row["resolution"],
                    }
                ),
            },
        )
        return self.one(tx, "issues", issue_id=iid)
