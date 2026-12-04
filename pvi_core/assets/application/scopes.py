"""Durable preparation use cases. No asset import, prediction, or evaluation side effects."""

import errno
import json
import os
import stat
import time
from datetime import datetime
from pathlib import Path

from sqlalchemy import text

from pvi_core.assets.scope_types import Selection
from pvi_core.jobs.public import SCOPE_PREPARE, scope_payload_version
from pvi_core.kernel.ingest_manifest import manifest_limit, validate_manifest
from pvi_core.kernel.tag_types import canonical, checksum, require
from pvi_core.kernel.types import PVIError, uid
from pvi_core.platform.file_safety import path_key


class ScopePreparations:
    def intent(self, tx, *args, **kwargs):
        return self.records.intent(tx, *args, **kwargs)

    def create_intent(self, tx, *args, **kwargs):
        return self.records.create_intent(tx, *args, **kwargs)

    def update_intent(self, tx, *args, **kwargs):
        return self.records.update_intent(tx, *args, **kwargs)

    def handoff(self, tx, *args, **kwargs):
        return self.records.handoff(tx, *args, **kwargs)

    def handoffs(self, tx, *args, **kwargs):
        return self.records.handoffs(tx, *args, **kwargs)

    def add_handoff(self, tx, *args, **kwargs):
        return self.records.add_handoff(tx, *args, **kwargs)

    def update_handoff(self, tx, *args, **kwargs):
        return self.records.update_handoff(tx, *args, **kwargs)

    def link_handoff(self, tx, *args, **kwargs):
        return self.records.link_handoff(tx, *args, **kwargs)

    def handoff_for_publication(self, tx, *args, **kwargs):
        return self.records.handoff_for_publication(tx, *args, **kwargs)

    def active_tag_intent(self, tx, *args, **kwargs):
        return self.records.active_tag_intent(tx, *args, **kwargs)

    def pending_batches(self, tx):
        return self.records.pending_batches(tx)

    def root_identity(self, library):
        return self.files.root(library)[1]

    def decode_limits(self):
        return self.images.model_dump() | {"max_bytes": self.files.images.source_limit("ingest", self.images)}

    def batch(self, tx, identity):
        return self.records.batch(tx, identity)

    def attempt(self, tx, identity):
        return self.records.attempt(tx, identity)

    def active_batch(self, tx):
        return self.records.active_batch(tx)

    def create_attempt(self, tx, *args):
        return self.records.create_attempt(tx, *args)

    def batch_item(self, tx, *args):
        return self.records.item(tx, *args)

    def batch_items(self, tx, identity):
        return self.records.items(tx, identity)

    def record_batch_item(self, tx, *args, **kwargs):
        return self.records.record_item(tx, *args, **kwargs)

    def batch_counts(self, tx, identity):
        return self.records.counts(tx, identity)

    def control_batch(self, tx, identity):
        return self.records.control(tx, identity)

    def finish_batch(self, tx, *args):
        return self.records.finish(tx, *args)

    def batch_result(self, tx, identity):
        return self.records.result(tx, identity)

    def batch_list(self, tx, *args):
        return self.records.batch_list(tx, *args)

    def preparation(self, tx, identity):
        return self.records.get(tx, identity)

    def inspect_item(self, library, row, entry, check):
        return self.files.inspect_item(library, row, entry, check, self.assets.thumbnail_for_digest)

    def __init__(self, store, assets, jobs, records, files, data_dir, images):
        self.store, self.assets, self.jobs, self.records, self.files = store, assets, jobs, records, files
        self.data_dir, self.images = data_dir, images
        self.budgets = {
            "max_files": 100000,
            "max_directories": 10000,
            "max_depth": 64,
            "max_total_bytes": 100 * 1024**3,
            "max_seconds": 1800,
            "max_manifest_bytes": 64 * 1024 * 1024,
        }
        # S2 injects the executor only after its recovery/scan contract is implemented.
        self.enqueue_batch = None

    def library(self, tx, identity):
        library = self.assets.library(tx, identity)
        require(library["enabled"], "LIBRARY_DISABLED")
        return library

    def check_policy(self, row):
        for key, maximum in {**self.budgets, "max_bytes": self.decode_limits()["max_bytes"]}.items():
            value = row["limits"].get(key)
            require(type(value) is int and 0 <= value <= maximum, "RESOURCE_POLICY_CHANGED")

    def browse(self, library_id, relative, cursor, limit):
        with self.store.read() as tx:
            library = self.library(tx, library_id)
        try:
            root, _ = self.files.root(library)
            rows, started = [], time.monotonic()
            for path in self.files.entries(root, relative):
                require(len(rows) < 5000 and time.monotonic() - started < 5, "BROWSE_LIMIT_EXCEEDED")
                row = {
                    "name": path.name,
                    "relative_path": path.relative_to(root).as_posix(),
                    "kind": "FILE",
                    "selectable": True,
                    "reason": None,
                }
                try:
                    info = self.files.inspect_metadata(path, root)
                    row["kind"] = "DIRECTORY" if stat.S_ISDIR(info.st_mode) else "FILE"
                    row["size"], row["mtime_ns"] = info.st_size, info.st_mtime_ns
                except (PVIError, OSError) as exc:
                    row.update(selectable=False, reason=getattr(exc, "code", "PATH_UNREADABLE"))
                rows.append(row)
            rows.sort(key=lambda r: (r["name"].casefold(), r["name"]))
            digest = checksum({"library_id": library_id, "relative_path": relative, "entries": rows})
            offset = 0
            if cursor:
                try:
                    old, number = cursor.split(":")
                    offset = int(number)
                    require(old == digest and 0 <= offset <= len(rows), "CURSOR_STALE")
                except ValueError as exc:
                    raise PVIError("INVALID_CURSOR", "Invalid directory cursor", 400) from exc
            return {
                "entries": rows[offset : offset + limit],
                "listing_revision": digest,
                "next_cursor": f"{digest}:{offset + limit}" if offset + limit < len(rows) else None,
            }
        except OSError as exc:
            raise PVIError("PATH_UNREADABLE", "Directory cannot be read", 409) from exc

    def prepare(self, tx, library_id, revision, selection, *, tag_context=None):
        library = self.library(tx, library_id)
        require(library["revision"] == revision, "REVISION_CONFLICT")
        require(not self.jobs.busy(tx, library_id), "LIBRARY_BUSY")
        root, root_id = self.files.root(library)
        f = selection.filters
        maximum = self.decode_limits()["max_bytes"]
        require(f.max_bytes is None or f.max_bytes <= maximum, "INVALID_SCOPE", status=422)
        limits = {
            **self.budgets,
            "max_bytes": f.max_bytes if f.max_bytes is not None else maximum,
        }
        require(f.min_bytes <= limits["max_bytes"], "INVALID_SCOPE", status=422)
        identity = uid()
        payload = {"preparation_id": identity}
        if tag_context is not None:
            payload["tag_context"] = tag_context
        payload["payload_version"] = scope_payload_version(payload)
        job = self.jobs.submit_scope(tx, library_id, payload)
        self.records.create(
            tx, identity, library, root_id, selection.model_dump(mode="json"), limits, job["job_id"]
        )
        return self.get(tx, identity)

    def get(self, tx, identity):
        row = self.records.get(tx, identity)
        job = self.jobs.get(tx, row["job_id"])
        state = job["state"]
        if row["accepted_batch_id"]:
            state = "ACCEPTED"
        elif state == "SUCCEEDED" and job["cancel_requested"]:
            state = "CANCELLED"
        elif state == "SUCCEEDED":
            state = "READY" if row["expires_at"] > time.time() else "EXPIRED"
        return {
            "preparation_id": identity,
            "library_id": row["library_id"],
            "revision": row["revision"],
            "state": state,
            "job_id": row["job_id"],
            "batch_id": row["accepted_batch_id"],
            "manifest_hash": row["manifest_hash"],
            "expires_at": row["expires_at"],
            "counts": job["checkpoint"],
            "error": job["error"],
            "selection": row["selection"],
            "limits": row["limits"],
            "accepted_batch_id": row["accepted_batch_id"],
            "available_actions": {
                "accept": {
                    "allowed": state == "READY" and self.enqueue_batch is not None,
                    "reason_code": None if self.enqueue_batch is not None else "SCOPE_EXECUTION_NOT_READY",
                },
                "cancel": {"allowed": state in {"QUEUED", "RUNNING", "READY"}},
            },
        }

    def cancel(self, tx, identity, revision):
        row = self.get(tx, identity)
        if row["accepted_batch_id"]:
            raise PVIError(
                "PREPARATION_ALREADY_ACCEPTED",
                "Preparation was already accepted",
                409,
                batch_id=row["accepted_batch_id"],
            )
        require(row["revision"] == revision, "REVISION_CONFLICT")
        if row["state"] not in {"QUEUED", "RUNNING", "READY"}:
            return row
        if self.jobs.get(tx, row["job_id"])["cancel_requested"]:
            return row
        if row["state"] == "READY":
            self.jobs.cancel_prepared_scope(tx, row["job_id"])
        else:
            self.jobs.cancel(tx, row["job_id"])
        self.records.bump(tx, identity)
        return self.get(tx, identity)

    def manifest(self, row):
        try:
            ref = row["manifest_ref"]
            require(
                isinstance(ref, str)
                and ref == f"ingest-manifests/{row['preparation_id']}-{row['manifest_hash']}.json"
                and "\\" not in ref
                and ":" not in ref
                and all(p not in {"", ".", ".."} for p in ref.split("/")),
                "MANIFEST_CORRUPT",
            )
            raw = self.files.read_manifest(self.data_dir, ref, manifest_limit(row))
            return validate_manifest(json.loads(raw), row)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise PVIError("MANIFEST_CORRUPT", "Frozen scope is missing or corrupt", 409) from exc

    def items(self, tx, identity, cursor, limit):
        summary = self.get(tx, identity)
        require(summary["state"] in {"READY", "ACCEPTED"}, "PREPARATION_NOT_READY")
        row = self.records.get(tx, identity)
        data = self.manifest(row)
        offset = 0
        if cursor:
            try:
                digest, raw = cursor.split(":")
                offset = int(raw)
                require(digest == row["manifest_hash"] and 0 <= offset <= len(data["items"]), "CURSOR_STALE")
            except ValueError as exc:
                raise PVIError("INVALID_CURSOR", "Invalid manifest cursor", 400) from exc
        items = data["items"][offset : offset + limit]
        return {
            "items": items,
            "next_cursor": f"{row['manifest_hash']}:{offset + limit}"
            if offset + limit < len(data["items"])
            else None,
        }

    def accept(self, tx, identity, revision, digest, validated=None):
        row = self.records.get(tx, identity)
        if row["accepted_batch_id"]:
            raise PVIError(
                "PREPARATION_ALREADY_ACCEPTED",
                "Preparation was already accepted",
                409,
                batch_id=row["accepted_batch_id"],
            )
        require(row["revision"] == revision, "REVISION_CONFLICT")
        require(row["manifest_hash"] == digest, "MANIFEST_CORRUPT")
        require(self.get(tx, identity)["state"] == "READY", "PREPARATION_EXPIRED")
        library = self.library(tx, row["library_id"])
        require(library["revision"] == row["library_revision"], "REVISION_CONFLICT")
        require(self.files.root(library)[1] == row["root_identity"], "ROOT_POLICY_VIOLATION")
        require(not self.jobs.busy(tx, row["library_id"]), "LIBRARY_BUSY")
        self.check_policy(row)
        require(self.enqueue_batch is not None, "SCOPE_EXECUTION_NOT_READY", status=503)
        data = self.manifest(row) if validated is None else validated
        if validated is not None:
            require(
                data["preparation_id"] == identity and data["manifest_hash"] == digest, "MANIFEST_CORRUPT"
            )
        require(data["items"], "SELECTION_EMPTY", status=422)
        # Future injected workflow must check auto settings and queue atomically in this tx.
        batch_id = self.records.accept(tx, row)
        job = self.enqueue_batch(tx, batch_id, row)
        return {"batch_id": batch_id, "job_id": job["job_id"], "revision": 1, "state": "QUEUED"}

    def run(self, job, stopping, *, on_ready=None):
        identity, token = job["job_id"], job["lease_token"]
        prep = job["payload"]["preparation_id"]
        last_saved = 0.0

        pending = {}
        latest_counts = None
        prefix = "scope-hash:" + job["library_id"] + ":"

        def flush(tx):
            if pending:
                tx.connection.execute(text("INSERT OR REPLACE INTO app_state(name,value) VALUES(:k,:v)"),
                                      [{"k": prefix + k, "v": v} for k, v in pending.items()])
                pending.clear()

        def record(key, stamp, digest):
            pending[key] = canonical([stamp, digest])
            if len(pending) >= 128:
                with self.store.write() as tx:
                    self.jobs.guard(tx, identity, token)
                    flush(tx)

        def progress(counts):
            nonlocal last_saved, latest_counts
            latest_counts = counts
            require(not stopping.is_set(), "PREPARATION_CANCELLED")
            if time.monotonic() - last_saved >= 0.25:
                with self.store.write() as tx:
                    state = self.jobs.guard(tx, identity, token)
                    require(not state["cancel_requested"], "PREPARATION_CANCELLED")
                    flush(tx)
                    self.jobs.checkpoint(tx, identity, token, counts)
                last_saved = time.monotonic()

        try:
            with self.store.write() as tx:
                self.jobs.guard(tx, identity, token)
                row = self.records.get(tx, prep)
                self.check_policy(row)
                library = self.library(tx, row["library_id"])
                require(library["revision"] == row["library_revision"], "REVISION_CONFLICT")
                self.records.bump(tx, prep)
            with self.store.read() as tx:
                condition = ""
                cache_condition = ""
                params = {"lib": row["library_id"], "lo": prefix, "hi": prefix[:-1] + ";"}
                nodes = row["selection"]["include"]
                if len(nodes) == 1 and nodes[0]["relative_path"]:
                    node = nodes[0]
                    key = path_key(Path(library["root"]) / node["relative_path"])
                    if node["kind"] == "FILE":
                        condition = " AND f.normalized_path=:path"
                        cache_condition = " AND name=:cache_path"
                        params.update(path=key, cache_path=prefix + key)
                    else:
                        start = key + os.sep
                        end = key + chr(ord(os.sep) + 1)
                        condition = " AND f.normalized_path>=:start AND f.normalized_path<:end"
                        params.update(start=start, end=end, lo=prefix + start, hi=prefix + end)
                catalog = tx.connection.execute(text("""
                    SELECT f.normalized_path,f.size,f.mtime_ns,a.sha256,a.created_at
                    FROM asset_files f JOIN assets a USING(asset_id)
                    WHERE f.library_id=:lib AND f.status='AVAILABLE'
                      AND a.retired_at IS NULL AND f.size IS NOT NULL
                """ + condition), params)
                known = {
                    path: ([size, mtime], digest, int(datetime.fromisoformat(created).timestamp() * 1e9))
                    for path, size, mtime, digest, created in catalog
                }
                cache = tx.connection.execute(text("""
                    SELECT name,value FROM app_state WHERE name>=:lo AND name<:hi
                """ + cache_condition), params)
                for name, value in cache:
                    known[name[len(prefix):]] = json.loads(value)
            items, counts = self.files.prepare(
                library,
                Selection.model_validate(row["selection"]),
                row["limits"],
                row["root_identity"],
                progress, known, record,
            )
            data = {
                key: row[key]
                for key in (
                    "preparation_id",
                    "library_id",
                    "library_revision",
                    "root_identity",
                    "selection",
                    "limits",
                )
            }
            data.update(format_version=1, items=items, counts=counts)
            digest = checksum(data)
            ref = f"ingest-manifests/{prep}-{digest}.json"
            encoded = canonical(data).encode("utf-8")
            require(len(encoded) <= row["limits"]["max_manifest_bytes"], "SCOPE_LIMIT_EXCEEDED",
                    f"清单大小超过 {row['limits']['max_manifest_bytes']} 字节。")
            self.files.write_manifest(self.data_dir, ref, f"{prep}-{token}-{uid()}", encoded)
            with self.store.write() as tx:
                state = self.jobs.guard(tx, identity, token)
                require(not stopping.is_set() and not state["cancel_requested"], "PREPARATION_CANCELLED")
                require(
                    self.library(tx, row["library_id"])["revision"] == row["library_revision"],
                    "REVISION_CONFLICT",
                )
                flush(tx)
                self.records.ready(tx, prep, ref, digest)
                self.jobs.checkpoint(tx, identity, token, counts)
                self.jobs.finish(tx, identity, token, "SUCCEEDED")
                if on_ready is not None:
                    # Readiness, acceptance and the queued ingestion either all commit or all roll back.
                    ready = self.records.get(tx, prep)
                    batch = self.accept(tx, prep, ready["revision"], digest, {
                        "preparation_id": prep, "manifest_hash": digest, "items": items,
                    })
                    on_ready(tx, batch)
        except (PVIError, OSError) as exc:
            if getattr(exc, "code", None) == "LEASE_LOST":
                raise
            code = getattr(
                exc, "code", "DISK_FULL" if getattr(exc, "errno", None) == errno.ENOSPC else "PATH_UNREADABLE"
            )
            with self.store.write() as tx:
                self.jobs.guard(tx, identity, token)
                flush(tx)
                if latest_counts is not None:
                    self.jobs.checkpoint(tx, identity, token, latest_counts)
                if stopping.is_set() and code == "PREPARATION_CANCELLED":
                    self.jobs.yield_claim(tx, identity, token, expected_kind=SCOPE_PREPARE)
                    return
                self.records.bump(tx, prep)
                self.jobs.finish(
                    tx,
                    identity,
                    token,
                    "CANCELLED" if code == "PREPARATION_CANCELLED" else "FAILED",
                    {"code": code, "message": exc.message if isinstance(exc, PVIError) else "读取扫描范围失败。"},
                )
