"""Machine-local model resources, independent of images and user tag assignments."""

import json
import os
from pathlib import Path

from sqlalchemy import text

from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import Settings


def installed():
    path = Path(
        os.environ.get("PVI_INSTALLED_TAG_MODELS")
        or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PVI-models/tags/models.json"
    )
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not (1 <= len(data["manifests"]) <= 2 and all(Path(p).is_file() for p in data["manifests"])):
            return None
        if not all(k in data for k in ("model_processes", "model_device_policy", "wd_allow_mixed_cuda")):
            return None
        return data
    except (OSError, ValueError, KeyError, TypeError):
        return None


def with_models(settings, resources):
    if not resources or settings.modules.vision_tagger:
        return settings
    data = settings.model_dump(mode="json")
    data["modules"].update(taxonomy=True, vision_tagger=True)
    data["model_processes"] = resources["model_processes"]
    if data["model_device_policy"] not in {"GPU_ONLY", "CPU_ONLY"}:
        data["model_device_policy"] = resources["model_device_policy"]
    data["wd_allow_mixed_cuda"] = resources["wd_allow_mixed_cuda"]
    try:
        return Settings.model_validate(data)
    except ValueError:
        return settings  # A removed model environment must not prevent opening the gallery.


def register_installed(c):
    resources = installed()
    if not resources or not c.settings.modules.vision_tagger:
        raise PVIError("MODELS_UNAVAILABLE", "当前项目没有可启用的本机模型。", 409)
    with c.store.read() as tx:
        if c.tags.sources.pointer(tx)["source_set_id"]:
            raise PVIError("SOURCE_SET_ACTIVE", "请保留当前已登记的模型配置。", 409)
    fps = [c.taggers.register(Path(p))["fingerprint"] for p in resources["manifests"]]
    return fps


def activate_installed(c, tx, fps):
    if c.tags.sources.pointer(tx)["source_set_id"]:
        raise PVIError("SOURCE_SET_ACTIVE", "来源集合已更新，请刷新。", 409)
    prior = tx.connection.execute(
        text("SELECT value FROM app_state WHERE name='installed-model-activation'")
    ).scalar()
    if prior:
        job = c.jobs.get(tx, prior)
        if job["state"] in {"QUEUED", "RUNNING"}:
            return {"job_id": prior}
    members = []
    for fp in fps:
        m = c.taggers.manifest(tx, fp)
        version = "installed-" + fp[:20]
        c.tags.register_vocabulary_data(
            tx,
            dict(
                format_version=1,
                version=version,
                namespace="installed",
                label_manifest_hash=m["labels"]["sha256"],
                mappings={},
            ),
        )
        policy = dict(
            thresholds=m["default_thresholds"],
            enabled_categories=sorted(set(m["default_thresholds"]) - {"artist", "meta", "provenance"}),
            mutual_exclusions=[],
            margin=0.05,
        )
        profile = c.tags.create_profile(
            tx, dict(tagger_fingerprint=fp, vocabulary_pack_version=version, policy=policy), m
        )
        members.append(dict(source_id=profile["model_source_id"], profile_id=profile["profile_id"]))
    source = c.source_sets.create(
        tx, dict(format_version=1, aggregation_version=1, conflict_groups=[], members=members)
    )
    frozen = c.source_sets.freeze(tx, source["source_set_id"], activate=True, required=[])
    job = c.source_sets.queue(tx, frozen)
    tx.connection.execute(
        text("INSERT OR REPLACE INTO app_state(name,value) VALUES('installed-model-activation',:j)"),
        {"j": job["job_id"]},
    )
    return job
