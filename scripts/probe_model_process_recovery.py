"""Controlled real-model acceptance for the managed process path; never enabled in production."""

import argparse
import json
from functools import wraps
from pathlib import Path
from uuid import uuid4

import psutil

from pvi_core.kernel.types import PVIError
from scripts.b3d_service_sampler import gpu_mib
from scripts.benchmark_b3d_service import TERMINAL, job, publish, results, service, wait_for
from scripts.probe_b3d_p1_aux import prepare
from scripts.probe_pixai_g3 import read_refs, submit, verify_publication
from scripts.probe_pixai_g3_interrupt import stale_session_rejected
from scripts.run_agent_host_acceptance import start_owned, stop_owned
from scripts.tagger_probe_support import atomic_report
from services.agent.client import AgentClient
from services.desktop.runtime_controller import RuntimeController


def install_fault_probe():
    from pvi_core.vision.model_process import ModelProcesses

    original = ModelProcesses.command

    def command(self):
        argv = original(self)
        anchor = "from services.worker.model_entry"
        argv[-1] = argv[-1].replace(
            anchor,
            "from scripts.probe_model_process_recovery import inject_after_first; inject_after_first(); "
            + anchor,
        )
        return argv

    ModelProcesses.command = command


def inject_after_first():
    from pvi_core.vision.adapters.pixai_tagger import PixaiTagger

    original = PixaiTagger.predict_with_evidence
    completed_gpu = 0

    @wraps(original)
    def predict(self, raw):
        nonlocal completed_gpu
        if self.device == "cuda:0" and completed_gpu == 1:
            raise PVIError("PREDICTOR_RESOURCE_EXHAUSTED", "controlled acceptance fault", 503)
        value = original(self, raw)
        completed_gpu += self.device == "cuda:0"
        return value

    PixaiTagger.predict_with_evidence = predict


def terminal(client, jid, health=lambda: None):
    return wait_for(lambda: job(client, jid), lambda row: row["state"] in TERMINAL, 150, health)


def check_and_publish(client, output, job_id, run_id, profile, assets, before, health=lambda: None):
    done = terminal(client, job_id, health)
    refs = read_refs(output, run_id)
    if (
        done["state"] != "SUCCEEDED"
        or {a[0] for a in refs} != set(assets)
        or not set(before) <= set(refs)
        or {r["asset_id"] for r in results(client, job_id) if r["state"] == "SUCCEEDED"} != set(assets)
    ):
        raise RuntimeError("job did not finish using the original selection and preserved references")
    accepted = publish(client, profile, assets)
    if terminal(client, accepted["job_id"], health)["state"] != "SUCCEEDED":
        raise RuntimeError("managed prediction publication failed")
    return {
        "job": done,
        "refs": refs,
        "publication": verify_publication(
            output, accepted["job_id"], refs, client.call("projection_readiness")
        ),
    }


def run(mode, manifest, fixture, output, wd_runtime):
    output.mkdir(parents=True, exist_ok=False)
    report = {"status": "RUNNING", "mode": mode}
    try:
        report["background_gpu_mib"] = gpu_mib()
        if report["background_gpu_mib"] > 4096:
            raise RuntimeError("managed smoke start gate")
        source, frozen = prepare(fixture, output, False)
        control = {}
        config = {
            "enabled": True,
            **dict(zip(("wd_ort_root", "wd_cuda_bin", "wd_cudnn_bin"), map(str, wd_runtime), strict=True)),
        }
        with service(
            output,
            manifest,
            frozen,
            source,
            "pixai",
            device_policy="AUTO",
            wd_allow_mixed_cuda=True,
            model_processes=config,
            control=control,
            managed_fault=mode == "fallback",
        ) as active:
            settings, client, assets, _, profile, health, _ = active
            if mode == "fallback":
                assets = assets[:3]
            report["old_epoch"] = client.call("runtime")["epoch"]
            prior_url = control["controller"].probe(settings)["url"]
            submitted = submit(client, output, profile, assets)
            jid, rid = submitted["job_id"], submitted["run_id"]
            report["original"] = {"job_id": jid, "run_id": rid}
            before = wait_for(lambda: read_refs(output, rid), bool, 90, health)
            report["checkpoint"] = before
            if mode == "fallback":
                proof = check_and_publish(client, output, jid, rid, profile, assets, before, health)
                active_recipe = proof["job"]["device_execution"]["current"]
                if (
                    sorted(r[3] for r in proof["refs"]) != ["cpu", "cpu", "cuda:0"]
                    or active_recipe["fallback_reason"] != "PREDICTOR_RESOURCE_EXHAUSTED"
                ):
                    raise RuntimeError("controlled GPU error did not persist CPU fallback")
                report.update(proof)
            elif mode == "cancel":
                client.call("cancel_job", path={"job_id": jid}, body={}, operation_key=uuid4().hex)
                if terminal(client, jid, health)["state"] != "CANCELLED":
                    raise RuntimeError("could not cancel a running prediction")
                after = read_refs(output, rid)
                if not set(before) <= set(after) or not 0 < len(after) < len(assets):
                    raise RuntimeError("cancel did not preserve the partial reference set")
                retry = client.call("retry_job", path={"job_id": jid}, body={}, operation_key=uuid4().hex)
                report.update(
                    cancelled_refs=after,
                    **check_and_publish(client, output, retry["job_id"], rid, profile, assets, after, health),
                )
            else:
                worker = psutil.Process(int((output / "worker-observer.pid").read_text()))
                if worker.pid not in {p.pid for p in control["root"].children(recursive=True)}:
                    raise RuntimeError("queue worker not owned by isolated service")
                candidates = [
                    p
                    for p in worker.children()
                    if any("services.worker.model_entry" in a for a in p.cmdline())
                ]
                if len(candidates) != 1:
                    raise RuntimeError("expected exactly one owned model process")
                model = candidates[0]
                report["old_processes"] = [worker.pid, model.pid]
                worker.kill()
                worker.wait(timeout=10)
                model.wait(timeout=10)
                report["old_model_retired"] = not model.is_running()
                after = read_refs(output, rid)
                report["interrupted_refs"] = after
                if (
                    not report["old_model_retired"]
                    or not set(before) <= set(after)
                    or len(after) >= len(assets)
                ):
                    raise RuntimeError("worker death did not leave a recoverable partial selection")
        if mode == "restart":
            controller = RuntimeController()
            try:
                start_owned(controller, settings, output / "backend.toml")
                client = AgentClient(settings)
                runtime = wait_for(lambda: client.call("runtime"), lambda r: r["worker_online"], 30)
                intent = json.loads((output / "intent.json").read_text())
                replay = client.call("predict", body=intent["body"], operation_key=intent["key"])
                if (
                    replay["job_id"] != jid
                    or replay["run_id"] != rid
                    or runtime["epoch"] == report["old_epoch"]
                    or not stale_session_rejected(prior_url, intent)
                ):
                    raise RuntimeError("restart changed original receipt or left old epoch/session active")
                report.update(
                    new_epoch=runtime["epoch"],
                    **check_and_publish(client, output, jid, rid, profile, assets, after),
                )
                if report["job"]["attempts"] < 2:
                    raise RuntimeError("restart did not resume the original claimed job")
            finally:
                report["restart_cleanup"] = stop_owned(controller, settings)
        report["status"] = "PASS"
    except BaseException as exc:
        report.update(status="ERROR", error=str(exc))
        raise
    finally:
        atomic_report(output / "managed-recovery.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "fixture", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--mode", choices=("cancel", "restart", "fallback"), required=True)
    parser.add_argument("--wd-runtime", nargs=3, type=Path, required=True)
    args = parser.parse_args()
    run(
        args.mode,
        args.manifest.resolve(),
        args.fixture.resolve(),
        args.output.resolve(),
        tuple(path.resolve(strict=True) for path in args.wd_runtime),
    )
