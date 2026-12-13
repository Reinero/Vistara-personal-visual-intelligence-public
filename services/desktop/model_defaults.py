"""Machine-local model resources, independent of images and user tag assignments."""

import json
import os
from pathlib import Path

from sqlalchemy import text

from pvi_core.kernel import pixai_compat
from pvi_core.kernel.tag_types import require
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
    members = [installed_member(c, tx, fp) for fp in fps]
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


def installed_member(c, tx, fp):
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
    return dict(source_id=profile["model_source_id"], profile_id=profile["profile_id"])


def pixai_activation_option(c, tx, fingerprint):
    members = c.tags.sources.pointer(tx)["members"]
    profiles = [c.tags.profile(tx, m["profile_id"]) for m in members]
    models = [c.taggers.manifest(tx, p["fingerprint"]) for p in profiles]
    wd = [i for i, model in enumerate(models) if model["adapter_id"] == "onnx-tagger-v1"]
    if len(wd) != 1:
        return None, None
    if len(members) == 1:
        return "add", None
    index = 1 - wd[0]
    old = models[index]
    if (len(members) == 2 and old["adapter_id"] == "pixai-local-v1"
            and old["tagger_id"] == "pixai-tagger-v1.0"
            and old["runtime_versions"].get("Pillow") == "12.3.0"
            and profiles[index]["fingerprint"] != fingerprint):
        if profiles[index]["fingerprint"] == pixai_compat.SOURCE and fingerprint == pixai_compat.RUNTIME:
            selected = tx.connection.exec_driver_sql(
                "SELECT value FROM app_state WHERE name=?", (pixai_compat.KEY,)
            ).scalar()
            return ("upgraded" if selected == fingerprint else "upgrade"), profiles[index]
        return "replace", profiles[index]
    return None, None


def pixai_activation_members(c, tx, fingerprint, expected_projection=None, replace_legacy=False):
    pointer = c.tags.sources.pointer(tx)
    if expected_projection is not None:
        require(pointer["projection_id"] == expected_projection, "SOURCE_SET_CONFLICT")
    members = pointer["members"]
    action, old = pixai_activation_option(c, tx, fingerprint)
    require(
        action == ("replace" if replace_legacy else "add"),
        "SOURCE_SET_ACTIVE", "当前模型来源已变化或需要单独确认。已保留原配置。"
    )
    require(
        not tx.connection.exec_driver_sql("""
            SELECT 1 FROM jobs WHERE state IN ('QUEUED','RUNNING')
            AND (kind IN ('workflows.tags.collection_complete','workflows.tags.predict',
                          'workflows.tags.source_set_build','workflows.tags.project')
                 OR kind LIKE 'workflows.%.ingest%' OR kind IN ('workflows.library_ingest',
                          'workflows.scoped_ingest','workflows.collection_followup')) LIMIT 1
        """).first(),
        "SOURCE_ACTIVATION_BUSY", "请在当前标签或入库任务结束后再切换搜索来源。"
    )
    if old is None:
        return members + [installed_member(c, tx, fingerprint)]
    new = c.taggers.manifest(tx, fingerprint)
    previous = c.taggers.manifest(tx, old["fingerprint"])
    require(all(new[key]["sha256"] == previous[key]["sha256"] for key in ("weights", "labels", "architecture")),
            "MODEL_MANIFEST_CHANGED", "新旧权重、架构或词表不同，需单独迁移。")
    profile = c.tags.create_profile(tx, dict(
        tagger_fingerprint=fingerprint, model_source_id=old["model_source_id"],
        vocabulary_pack_version=old["vocabulary_version"], policy=old["policy"],
    ), new)
    return [m if m["profile_id"] != old["profile_id"] else
            dict(source_id=m["source_id"], profile_id=profile["profile_id"]) for m in members]


def upgrade_pixai_runtime(c, tx, fingerprint, expected_projection):
    pointer = c.tags.sources.pointer(tx)
    require(pointer["projection_id"] == expected_projection, "SOURCE_SET_CONFLICT")
    action, profile = pixai_activation_option(c, tx, fingerprint)
    require(action in {"upgrade", "upgraded"}, "MODEL_RUNTIME_MISMATCH")
    if action == "upgrade":
        require(fingerprint == pixai_compat.RUNTIME and profile["fingerprint"] == pixai_compat.SOURCE,
                "MODEL_RUNTIME_MISMATCH")
        require(c.jobs.background_paused(tx) and not tx.connection.exec_driver_sql(
            "SELECT 1 FROM jobs WHERE state='RUNNING' UNION ALL "
            "SELECT 1 FROM app_state WHERE name='paused-worker-permit' LIMIT 1"
        ).first(), "SOURCE_ACTIVATION_BUSY", "请先暂停后台并等待在途任务结算。")
        from pvi_core.vision.device_policy import build_pixai_recipe

        runtime = c.taggers.manifest(tx, fingerprint)
        from pvi_core.vision.pixai_devices import effective_policy, selected_device

        device = selected_device()
        mode = effective_policy(c.settings.model_device_policy, device)
        capability = None if mode == "CPU_ONLY" else device.get("capability")
        actual = build_pixai_recipe(runtime, fingerprint, "gpu" if capability else "cpu", capability=capability)
        recipe = pixai_compat.compatible_recipe(actual, device_verified=True)
        c.taggers.register_execution_recipe(tx, recipe, profile["fingerprint"])
        tx.connection.exec_driver_sql("INSERT INTO app_state(name,value) VALUES(?,?)",
                                      (pixai_compat.KEY, fingerprint))
        c.store.audit(tx, "pixai.runtime.upgrade", fingerprint, {"source": profile["fingerprint"]})
    return {"source": profile["fingerprint"], "runtime": fingerprint, "projection": expected_projection}


def activate_managed_pixai(c, tx, fingerprint, expected_projection=None, replace_legacy=False):
    members = pixai_activation_members(c, tx, fingerprint, expected_projection, replace_legacy)
    pointer = c.tags.sources.pointer(tx)
    definition = c.tags.sources.definition(tx, pointer["source_set_id"])
    source = c.source_sets.create(tx, definition | {"members": members})
    # Explicit source activation preserves the published WD index membership.
    # Pending predictions from either source remain outside the rebuilt index.
    frozen = c.source_sets.freeze(tx, source["source_set_id"], activate=True,
                                 required=[], automatic=True, omit_unprocessed=True)
    return c.source_sets.queue(tx, frozen)
