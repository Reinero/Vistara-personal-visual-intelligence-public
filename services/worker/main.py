import errno
import logging
import threading
import time

import psutil
from filelock import FileLock

from pvi_core.jobs.public import COLLECTION_FOLLOWUP, DIGIKAM_THUMBNAIL_REUSE, THUMBNAIL_COMPACTION
from pvi_core.kernel.types import PVIError, uid
from pvi_core.workflows.tag_publication_pending import reconcile_publication
from services.worker.collection_automation import run_followup, watch_collections

logger = logging.getLogger(__name__)


def renew_claim(jobs, job, finished, interval):
    delay = interval
    while not finished.wait(delay):
        try:
            jobs.heartbeat(job["job_id"], job["lease_token"])
        except PVIError as exc:
            if exc.code == "LEASE_LOST":
                return  # Normal race with terminal commit or lease takeover.
            if exc.code == "DATABASE_BUSY":
                if delay == interval:
                    logger.warning("Task heartbeat delayed by database contention; retrying")
                delay = 0.25
                continue
            logger.exception("Task heartbeat failed")
            return
        except Exception:
            logger.exception("Task heartbeat failed")
            return
        delay = interval


def parallel_headroom(*, admitting=True):
    # Keep the existing 12 GiB heavy-work admission boundary. Count child
    # processes as well as the worker and reserve room for the CPU model.
    gib = 1024**3
    try:
        if psutil.virtual_memory().available < 4 * gib:
            return False
        host = psutil.Process()
        used = host.memory_info().rss + sum(
            child.memory_info().rss for child in host.children(recursive=True)
        )
    except (OSError, psutil.Error):
        return False
    reserve = 4 * gib if admitting else 0
    return used + reserve < 12 * gib


def stop_people_on_pressure(stopping, people_stopping, done):
    while not done.wait(0.25):
        if stopping.is_set() or not parallel_headroom(admitting=False):
            people_stopping.set()
            return


class BackgroundStop:
    """Expose a durable pause request at existing recoverable worker boundaries."""
    def __init__(self, container, stopping):
        self.container = container
        self.stopping = stopping
        self.next_poll = 0
        self.held = False

    def is_set(self):
        if self.stopping.is_set() or self.held:
            return True
        if time.monotonic() >= self.next_poll:
            with self.container.store.read() as tx:
                self.held = self.container.jobs.background_paused(tx)
            self.next_poll = time.monotonic() + 0.35
        return self.held

    def wait(self, seconds):
        return self.is_set() or self.stopping.wait(seconds) or self.is_set()


def execute_job(container, job, stopping):
    finished = threading.Event()

    heartbeat = threading.Thread(
        target=renew_claim,
        args=(container.jobs, job, finished, container.settings.jobs.heartbeat_seconds),
        daemon=True,
    )
    heartbeat.start()
    try:
        if job["kind"] not in {
            "people.scan",
            COLLECTION_FOLLOWUP,
            THUMBNAIL_COMPACTION,
            DIGIKAM_THUMBNAIL_REUSE,
            "workflows.digikam_import",
            "workflows.collection_remove",
            "assets.rendition_prepare",
            "assets.scope_prepare",
            "assets.selection_prepare",
            "assets.member_selection_prepare",
            "collections.manual_members",
            "assets.organization_batch",
            "workflows.scoped_ingest",
            "workflows.retrieval.sealed",
            "workflows.tags.project",
            "workflows.tags.source_set_build",
            "workflows.tags.predict",
            "workflows.tags.legacy_import",
            "workflows.library_ingest",
            "workflows.rebuild_visual",
            "evaluation.annotation.prepare",
            "evaluation.annotation.candidates",
            "workflows.annotation.rank",
            "evaluation.annotation.report",
        } or job["payload"].get("payload_version") not in (
            {1, 2} if job["kind"] in {"workflows.tags.predict", "assets.scope_prepare"} else {1}
        ):
            raise PVIError("HANDLER_UNAVAILABLE", "Unsupported task kind or payload", 409)
        if job["kind"] in {"people.scan", "assets.scope_prepare", "workflows.library_ingest",
                            "assets.thumbnail_compaction", "assets.digikam_thumbnail_reuse",
                            "workflows.tags.source_set_build", "workflows.scoped_ingest", "workflows.tags.predict",
                            "workflows.tags.legacy_import", "workflows.tags.project", "workflows.digikam_import",
                            "workflows.collection_remove", COLLECTION_FOLLOWUP, "collections.manual_members",
                            "assets.selection_prepare", "assets.member_selection_prepare", "assets.organization_batch"}:
            job["resume_on_stop"] = True
            stopping = BackgroundStop(container, stopping)
        if job["kind"] == "people.scan":
            from services.worker.people_scan import run

            run(container, job, stopping)
        elif job["kind"] == COLLECTION_FOLLOWUP:
            run_followup(container, job, stopping)
        elif job["kind"] == THUMBNAIL_COMPACTION:
            from services.worker.thumbnail_compaction import run

            run(container, job, stopping)
        elif job["kind"] == "workflows.collection_remove":
            from pvi_core.workflows.collection_lifecycle import run_removal

            run_removal(container, job, stopping)
        elif job["kind"] == "workflows.digikam_import":
            from pvi_core.workflows.digikam_import import run

            run(container, job, stopping)
        elif job["kind"] == DIGIKAM_THUMBNAIL_REUSE:
            from pvi_core.workflows.digikam_thumbnail_reuse import run

            run(container, job, stopping)
        elif job["kind"] == "assets.rendition_prepare":
            container.renditions.run(job, stopping)
        elif job["kind"] == "collections.manual_members":
            container.manual_member_batches.run(job, stopping)
        elif job["kind"] == "assets.member_selection_prepare":
            container.selections.run(job, stopping)
        elif job["kind"] == "assets.organization_batch":
            container.organization_batches.run(job, stopping)
        elif job["kind"] == "assets.selection_prepare":
            container.selections.run(job, stopping)
        elif job["kind"] == "workflows.scoped_ingest":
            container.scoped_ingest.run(job, stopping)
        elif job["kind"] == "assets.scope_prepare":
            tagged = job["payload"]["payload_version"] == 2
            if tagged != ("tag_context" in job["payload"]):
                raise PVIError("HANDOFF_CORRUPT", "扫描请求的任务版本与模型选择不一致。", 409)
            if tagged:
                container.ingest_tagging.run_scan_request(job, stopping)
            else:
                container.scopes.run(job, stopping)
        elif job["kind"] == "workflows.tags.source_set_build":
            container.source_sets.run(job, stopping)
        elif job["kind"] == "workflows.tags.project":
            container.tag_projection.run(job, stopping)
        elif job["kind"] in {"workflows.tags.predict", "workflows.tags.legacy_import"}:
            if job["kind"] == "workflows.tags.predict" and container.tagging.model_processes:
                container.tagging.run_isolated(job, stopping)
            else:
                container.tagging.run(job, stopping)
        elif job["kind"] == "workflows.retrieval.sealed":
            container.sealed_workflow.run(job, stopping)
        elif job["kind"] in {
            "evaluation.annotation.candidates",
            "workflows.annotation.rank",
            "evaluation.annotation.report",
        }:
            if not container.annotations.enabled or (
                job["kind"] != "evaluation.annotation.candidates" and not container.evaluation.compute
            ):
                with container.store.write() as tx:
                    container.jobs.finish(
                        tx,
                        job["job_id"],
                        job["lease_token"],
                        "CANCELLED",
                        {"code": "MODULE_DISABLED", "message": "相关评测能力已停用"},
                    )
            else:
                container.evaluation_workflows.run(job, stopping)
        elif job["kind"] == "evaluation.annotation.prepare":
            if not container.annotations.enabled:
                with container.store.write() as tx:
                    container.jobs.finish(
                        tx,
                        job["job_id"],
                        job["lease_token"],
                        "CANCELLED",
                        {"code": "MODULE_DISABLED", "message": "标注模块已停用"},
                    )
            else:
                container.annotations.prepare(job, stopping)
        elif job["kind"] == "workflows.rebuild_visual":
            if not container.indexing:
                raise PVIError("ENCODER_NOT_READY", "Vision is disabled", 503)
            container.indexing.run(job, stopping)
        else:
            container.workflows.run(job, stopping)
    except Exception as exc:
        if isinstance(exc, PVIError) and exc.code == "LEASE_LOST":
            return
        logger.error("Task %s failed (%s)", job["job_id"], type(exc).__name__)
        try:
            with container.store.write() as tx:
                container.jobs.finish(
                    tx,
                    job["job_id"],
                    job["lease_token"],
                    "FAILED",
                    {
                        "code": "DISK_FULL"
                        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC
                        else getattr(exc, "code", "TASK_FAILED"),
                        "message": "Task failed; inspect local diagnostics",
                    },
                )
        except PVIError:
            pass
    finally:
        try:
            if isinstance(stopping, BackgroundStop) and stopping.is_set():
                with container.store.write() as tx:
                    latest = container.jobs.get(tx, job["job_id"])
                    if latest["state"] == "RUNNING" and latest["lease_token"] == job["lease_token"]:
                        container.jobs.yield_claim(tx, job["job_id"], job["lease_token"])
        finally:
            finished.set()
            heartbeat.join(timeout=2)


def run_worker(container, stopping=None, once=False, on_acquired=None):
    stopping = stopping or threading.Event()
    owner = uid()
    epoch = container.store.epoch()
    last_tag_reconcile = 0.0
    # OS-held lock prevents recovery while a stalled worker still owns CPU/GPU resources.
    with (
        FileLock(str(container.settings.data_dir / "runtime" / "worker.lock"), timeout=0),
        watch_collections(container, stopping, epoch, once),
    ):
        if on_acquired is not None:
            on_acquired()
        from pvi_core.workflows.digikam_thumbnail_reuse import ensure

        with container.store.write() as tx:
            container.jobs.recover_claims(tx)
            ensure(container, tx)
        from services.worker.people_scan import clean_terminal_workspaces
        last_cleanup = 0.0
        while not stopping.is_set():
            if time.monotonic() - last_cleanup >= 10:
                clean_terminal_workspaces(container)
                last_cleanup = time.monotonic()
            if container.store.epoch() != epoch:
                return
            with container.store.read() as tx:
                held = container.jobs.background_paused(tx)
            if held:
                if once:
                    return
                stopping.wait(0.5)
                continue
            if time.monotonic() - last_tag_reconcile >= 5:
                try:
                    reconcile_publication(container.source_sets)
                    container.tag_projection.reconcile()
                except PVIError as exc:
                    logger.warning("Tag reconciliation deferred (%s)", exc.code)
                last_tag_reconcile = time.monotonic()
            try:
                container.manual_member_batches.reconcile()
                container.selections.reconcile_members()
                container.scoped_ingest.reconcile()
                container.ingest_tagging.reconcile()
                if (
                    not once
                    and container.settings.jobs.overlap_people_with_tags
                    and container.tagging.model_processes
                    and parallel_headroom()
                ):
                    job = container.jobs.claim(owner, prefer_gpu_pair=True)
                else:
                    job = container.jobs.claim(owner)
                if not job:
                    container.scoped_ingest.reconcile()
                    container.ingest_tagging.reconcile()
            except PVIError as exc:
                if once or exc.code != "DATABASE_BUSY":
                    raise
                stopping.wait(0.5)
                continue
            if not job:
                if once:
                    return
                stopping.wait(0.5)
                continue
            paired = job.get("paired_people_job")
            overlap = None
            monitor = None
            parallel_done = threading.Event()
            if paired and not stopping.is_set() and parallel_headroom():
                try:
                    other = container.jobs.claim(owner, people_job=paired)
                except PVIError as exc:
                    if exc.code != "DATABASE_BUSY":
                        raise
                    logger.warning("People overlap delayed by database contention")
                    other = None
                if other:
                    job["parallel_people"] = other["parallel_people"] = True
                    people_stopping = threading.Event()
                    overlap = threading.Thread(target=execute_job, args=(container, other, people_stopping))
                    monitor = threading.Thread(
                        target=stop_people_on_pressure, args=(stopping, people_stopping, parallel_done)
                    )
                    overlap.start()
                    monitor.start()
            try:
                execute_job(container, job, stopping)
            finally:
                if overlap:
                    try:
                        overlap.join()
                    finally:
                        parallel_done.set()
                        monitor.join()
            try:
                if not stopping.is_set():
                    reconcile_publication(container.source_sets)
                container.tag_projection.reconcile()
            except PVIError as exc:
                logger.warning("Tag reconciliation deferred (%s)", exc.code)
            try:
                container.scoped_ingest.reconcile()
                container.ingest_tagging.reconcile()
            except PVIError as exc:
                if once or exc.code != "DATABASE_BUSY":
                    raise
            if once:
                return
            if job["kind"] == THUMBNAIL_COMPACTION:
                stopping.wait(0.05)
