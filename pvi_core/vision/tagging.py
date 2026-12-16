"""Vision owns local model registration and complete immutable prediction outputs."""

import csv
import hashlib
import io
import json
import math
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Literal

from pydantic import Field

from pvi_core.kernel import pixai_compat
from pvi_core.kernel.execution_recipes import validate_recipe
from pvi_core.kernel.model_inputs import validate_evidence
from pvi_core.kernel.tag_types import canonical, checked, checksum, require
from pvi_core.kernel.types import PVIError, now, uid
from pvi_core.platform.config import StrictModel
from pvi_core.vision.adapters.prediction_pack import (
    PACK_ROOT,
    PredictionPackReaders,
    encode_output,
    read_frame,
)


class FileSpec(StrictModel):
    path: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class Preprocess(StrictModel):
    size: int = Field(ge=32, le=2048)
    layout: Literal["NHWC", "NCHW"]
    color: Literal["RGB", "BGR"]
    normalization: Literal["RAW255", "UNIT", "IMAGENET"]
    alpha: Literal["WHITE"] = "WHITE"
    resize: Literal["PAD_BICUBIC"] = "PAD_BICUBIC"
    exif: Literal["TRANSPOSE"] = "TRANSPOSE"


class Manifest(StrictModel):
    format_version: Literal[1]
    tagger_id: str = Field(min_length=1, max_length=100)
    revision: str = Field(min_length=1, max_length=100)
    adapter_id: Literal["onnx-tagger-v1"]
    weights: FileSpec
    labels: FileSpec
    preprocess: Preprocess
    output_type: Literal["probabilities", "logits"]
    output_dimension: int = Field(ge=1, le=100000)
    license_ref: str = Field(min_length=1, max_length=1000)
    default_thresholds: dict[str, float]
    runtime: Literal["onnxruntime-cpu-v1"]
    runtime_versions: dict[str, str]


def read_labels(path, expected_hash=None):
    with path.open("rb") as f:
        raw = f.read(64 * 1024 * 1024 + 1)
    require(len(raw) <= 64 * 1024 * 1024, "MODEL_MANIFEST_INVALID")
    if expected_hash:
        require(hashlib.sha256(raw).hexdigest() == expected_hash, "MODEL_MANIFEST_CHANGED")
    if path.suffix.lower() == ".csv":
        rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
        categories = {"0": "general", "4": "character", "9": "rating"}
        return [
            {"label_id": str(i), "name": r["name"], "category": categories.get(r["category"], r["category"])}
            for i, r in enumerate(rows)
        ]
    return json.loads(raw.decode("utf-8-sig"))


def file_hash(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def model_files(m):
    return (
        ("weights", "labels", "architecture")
        if m["adapter_id"] == "pixai-local-v1"
        else ("weights", "labels")
    )


def content_identity(m):
    return {**m, **{key: {"sha256": m[key]["sha256"]} for key in model_files(m)}}


class TaggerRegistry:
    def __init__(self, store, repo, data_dir):
        self.store, self.repo, self.root = store, repo, data_dir

    def register(self, path):
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
            from pvi_core.vision.pixai_contract import (
                RUNTIME_PACKAGES,
                PixaiManifest,
                architecture_bytes,
                read_architecture,
            )

            schema = (
                PixaiManifest
                if isinstance(raw, dict) and raw.get("adapter_id") == "pixai-local-v1"
                else Manifest
            )
            m = schema.model_validate(raw).model_dump()
            for key in model_files(m):
                p = (Path(path).parent / m[key]["path"]).resolve()
                require(p.is_file() and file_hash(p) == m[key]["sha256"], "MODEL_MANIFEST_CHANGED")
                m[key]["path"] = str(p)
            require(
                set(m["runtime_versions"])
                == (
                    RUNTIME_PACKAGES
                    if m["adapter_id"] == "pixai-local-v1"
                    else {"onnxruntime", "numpy", "Pillow"}
                )
                and all(m["runtime_versions"].values()),
                "MODEL_MANIFEST_INVALID",
            )
            labels = read_labels(Path(m["labels"]["path"]), m["labels"]["sha256"])
            require(
                isinstance(labels, list) and len(labels) == m["output_dimension"], "MODEL_MANIFEST_CHANGED"
            )
            require(
                all(
                    isinstance(r, dict)
                    and set(r) == {"label_id", "name", "category"}
                    and all(isinstance(v, str) and 0 < len(v) <= 512 for v in r.values())
                    for r in labels
                ),
                "MODEL_MANIFEST_CHANGED",
            )
            require(
                len({r["label_id"] for r in labels}) == len(labels)
                and len({r["name"] for r in labels}) == len(labels),
                "MODEL_MANIFEST_CHANGED",
            )
            require(
                set(m["default_thresholds"]) == {r["category"] for r in labels}
                and all(math.isfinite(v) and 0 <= v <= 1 for v in m["default_thresholds"].values()),
                "MODEL_MANIFEST_CHANGED",
            )
            m["label_data"] = labels
            if m["adapter_id"] == "pixai-local-v1":
                read_architecture(architecture_bytes(m["architecture"]["path"]), m, labels)
            # Location is not part of content identity. Persist paths only for local runtime access.
            identity = content_identity(m)
            fp = checksum(identity)
            if m["adapter_id"] == "pixai-local-v1" and m["tagger_id"] == "pixai-tagger-v1.0":
                require(fp in {pixai_compat.SOURCE, pixai_compat.RUNTIME}, "MODEL_MANIFEST_CHANGED")
            with self.store.write() as tx:
                existing = self.repo.rows(
                    tx, "tagger_manifests", tagger_id=m["tagger_id"], revision=m["revision"]
                )
                if existing:
                    require(existing[0]["fingerprint"] == fp, "MODEL_REVISION_CONFLICT")
                    # Explicit local registration may rebind paths after restore, but never content.
                    self.repo.update(
                        tx,
                        "tagger_manifests",
                        {"fingerprint": fp},
                        {"manifest_json": canonical(m), "checksum": checksum(m)},
                    )
                else:
                    self.repo.insert(
                        tx,
                        "tagger_manifests",
                        {
                            "fingerprint": fp,
                            "tagger_id": m["tagger_id"],
                            "revision": m["revision"],
                            "manifest_json": canonical(m),
                            "checksum": checksum(m),
                            "created_at": now(),
                        },
                    )
                self.store.audit(tx, "tagger.register", fp, {"tagger_id": m["tagger_id"]})
            return {"fingerprint": fp, "tagger_id": m["tagger_id"], "revision": m["revision"]}
        except (ValueError, KeyError, OSError, TypeError) as e:
            raise PVIError("MODEL_MANIFEST_INVALID", "本地模型声明或词表格式无效", 422) from e

    def manifest(self, tx, fp):
        rows = self.repo.rows(tx, "tagger_manifests", fingerprint=fp)
        require(rows, "NOT_FOUND", status=404)
        m = checked(rows[0]["manifest_json"], rows[0]["checksum"])
        try:
            identity = content_identity(m)
            require(
                checksum(identity) == fp
                and m["tagger_id"] == rows[0]["tagger_id"]
                and m["revision"] == rows[0]["revision"],
                "MODEL_MANIFEST_CHANGED",
            )
        except (KeyError, TypeError) as e:
            raise PVIError("MODEL_MANIFEST_CHANGED", "模型登记内容不一致", 409) from e
        return m

    def verify(self, m):
        try:
            require(
                all(file_hash(Path(m[k]["path"])) == m[k]["sha256"] for k in model_files(m)),
                "MODEL_MANIFEST_CHANGED",
            )
        except OSError as e:
            raise PVIError("PREDICTOR_UNAVAILABLE", "本地模型文件不可用", 503) from e

    def models(self, tx):
        result = []
        for r in self.repo.rows(tx, "tagger_manifests"):
            try:
                m = self.manifest(tx, r["fingerprint"])
            except PVIError as exc:
                result.append(
                    {
                        "fingerprint": r["fingerprint"],
                        "tagger_id": r["tagger_id"],
                        "revision": r["revision"],
                        "output_dimension": 0,
                        "categories": [],
                        "label_manifest_hash": None,
                        "available": False,
                        "reason_code": exc.code,
                        "runtime": None,
                        "default_thresholds": {},
                    }
                )
                continue
            result.append(
                {
                    "fingerprint": r["fingerprint"],
                    "tagger_id": r["tagger_id"],
                    "revision": r["revision"],
                    "output_dimension": m["output_dimension"],
                    "categories": sorted({x["category"] for x in m["label_data"]}),
                    "label_manifest_hash": m["labels"]["sha256"],
                    "available": all(Path(m[k]["path"]).is_file() for k in model_files(m)),
                    "runtime": m["runtime"],
                    "default_thresholds": m["default_thresholds"],
                }
            )
        return result

    def register_execution_recipe(self, tx, recipe, fingerprint):
        recipe_id = validate_recipe(recipe, fingerprint)
        self.manifest(tx, fingerprint)
        existing = self.repo.rows(tx, "tag_execution_recipes", execution_recipe_id=recipe_id)
        if existing:
            self.execution_recipe(tx, recipe_id, fingerprint)
        else:
            self.repo.insert(
                tx,
                "tag_execution_recipes",
                {
                    "execution_recipe_id": recipe_id,
                    "fingerprint": fingerprint,
                    "recipe_json": canonical(recipe),
                },
            )
        return recipe_id

    def execution_recipe(self, tx, recipe_id, fingerprint):
        rows = self.repo.rows(
            tx, "tag_execution_recipes", execution_recipe_id=recipe_id, fingerprint=fingerprint
        )
        require(len(rows) == 1, "MODEL_EXECUTION_RECIPE_REQUIRED")
        recipe = checked(rows[0]["recipe_json"], recipe_id)
        require(validate_recipe(recipe, fingerprint) == recipe_id, "MODEL_EXECUTION_RECIPE_INVALID")
        return recipe

    def create_device_state(self, tx, run_id, fingerprint, recipe_id, reason):
        self.repo.insert(
            tx,
            "tag_run_device_state",
            {
                "run_id": run_id,
                "fingerprint": fingerprint,
                "active_recipe_id": recipe_id,
                "fallback_reason": reason,
                "fallback_asset_id": None,
            },
        )

    def device_state(self, tx, run_id):
        rows = self.repo.rows(tx, "tag_run_device_state", run_id=run_id)
        return rows[0] if rows else None

    def switch_to_cpu(self, tx, run_id, old_recipe, cpu_recipe, reason, asset_id):
        state = self.device_state(tx, run_id)
        require(
            state and state["active_recipe_id"] == old_recipe and not state["fallback_reason"],
            "MODEL_EXECUTION_STATE_INVALID",
        )
        self.repo.update(
            tx,
            "tag_run_device_state",
            {"run_id": run_id},
            {
                "active_recipe_id": cpu_recipe,
                "fallback_reason": reason,
                "fallback_asset_id": asset_id,
            },
        )

    def record_run_prediction(self, tx, run_id, asset_id, prediction_id):
        self.repo.insert(
            tx,
            "tag_run_prediction_refs",
            {"run_id": run_id, "asset_id": asset_id, "prediction_id": prediction_id},
        )

    def run_prediction(self, tx, run_id, asset_id):
        rows = self.repo.rows(tx, "tag_run_prediction_refs", run_id=run_id, asset_id=asset_id)
        require(len(rows) == 1, "MODEL_EXECUTION_STATE_INVALID")
        return self.prediction(tx, rows[0]["prediction_id"])

    def cached(self, tx, sha, fp, execution_recipe_id=None):
        asset_id = self.repo.current_asset_id(tx, sha)
        if not asset_id:
            return None
        rows = self.repo.rows(
            tx,
            "tag_prediction_artifacts",
            asset_id=asset_id,
            fingerprint=fp,
            execution_recipe_id=execution_recipe_id,
        )
        return rows[0] if rows else None

    def reusable_prediction(self, tx, sha, fp, recipe_id):
        row = self.cached(tx, sha, fp, recipe_id)
        if row is None and fp == pixai_compat.SOURCE and recipe_id == pixai_compat.NEW_GPU:
            row = self.cached(tx, sha, fp, pixai_compat.OLD_GPU)
        return row

    def pack_readers(self):
        return PredictionPackReaders(self.root)

    def _read_output(self, row, packs):
        ref, digest = row["output_ref"], row["checksum"]
        if ref.startswith(PACK_ROOT + "/"):
            if packs is None:
                with closing(self.pack_readers()) as pack_reader:
                    return pack_reader.read(ref, digest), True
            return packs.read(ref, digest), True
        path = (self.root / ref).resolve()
        require(path.is_relative_to((self.root / "tag-predictions").resolve()), "TAG_ARTIFACT_INVALID")
        if path.suffix == ".zst":
            return read_frame(path, digest), True
        try:
            return path.read_bytes(), False
        except FileNotFoundError:
            # Cleanup can replace an already referenced loose copy losslessly.
            if ref != f"tag-predictions/{digest}.json":
                raise
            frame = path.with_suffix(".json.zst")
            require(frame.resolve() == frame, "TAG_ARTIFACT_INVALID")
            return read_frame(frame, digest), True

    def output(self, row, packs=None):
        try:
            raw, _verified = self._read_output(row, packs)
            return self.decode_output(raw, row)
        except (OSError, ValueError, KeyError, ImportError, sqlite3.DatabaseError) as e:
            raise PVIError("TAG_ARTIFACT_INVALID", "预测工件不可用", 409) from e

    @staticmethod
    def decode_output(raw, row):
        # Current outputs are already canonical. Older JSON may need normalization.
        if hashlib.sha256(raw).hexdigest() == row["checksum"]:
            try:
                output = json.loads(raw.decode("utf-8"))
            except ValueError as exc:
                raise PVIError("TAG_ARTIFACT_INVALID", "标签工件损坏", 409) from exc
            require(isinstance(output, dict), "TAG_ARTIFACT_INVALID")
        else:
            output = checked(raw.decode("utf-8"), row["checksum"])
        require(
            output.get("asset_sha256") == row["asset_sha256"]
            and output.get("fingerprint") == row["fingerprint"]
            and output.get("label_manifest_hash") == row["label_manifest_hash"]
            and output.get("execution_recipe_id") == row.get("execution_recipe_id")
            and isinstance(output.get("scores"), list)
            and all(
                type(v) in (int, float) and math.isfinite(v) and 0 <= v <= 1 for v in output["scores"]
            ),
            "TAG_ARTIFACT_INVALID",
        )
        return output

    def verify_reused_output(self, row, asset, fp, *, packs, validate):
        # The stable chunk fingerprint binds the same validated references and
        # model recipe. Recheck the file content, without reinterpreting scores.
        require(
            row["asset_id"] == asset["asset_id"]
            and row["asset_sha256"] == asset["sha256"]
            and row["fingerprint"] == fp,
            "TAG_ARTIFACT_INVALID",
        )
        try:
            raw, verified = self._read_output(row, packs)
        except (OSError, ValueError, KeyError, ImportError, sqlite3.DatabaseError) as e:
            raise PVIError("TAG_ARTIFACT_INVALID", "预测工件不可用", 409) from e
        if not verified and hashlib.sha256(raw).hexdigest() != row["checksum"]:
            # Legacy text may have a noncanonical representation.
            validate(row, asset)

    def validated_output(self, tx, row, asset, fp, *, packs=None):
        return self.output_validator(tx, fp, packs=packs)(row, asset)

    def output_validator(self, tx, fp, *, packs=None, manifests=None):
        """Cache verified model metadata per build; recipes stay transaction-local."""
        manifest = None
        recipes = set()

        def validate(row, asset):
            nonlocal manifest
            require(
                row["asset_id"] == asset["asset_id"]
                and row["asset_sha256"] == asset["sha256"]
                and row["fingerprint"] == fp,
                "TAG_ARTIFACT_INVALID",
            )
            if manifest is None:
                if manifests is not None and fp in manifests:
                    manifest = manifests[fp]
                else:
                    manifest = self.manifest(tx, fp)
                    if manifests is not None:
                        manifests[fp] = manifest
            return self._validated_output(tx, row, asset, fp, manifest, recipes, packs)

        return validate

    def _validated_output(self, tx, row, asset, fp, manifest, recipes, packs=None):
        output = self.output(row) if packs is None else self.output(row, packs)
        self.validate_payload(output, row, asset, fp, manifest)
        recipe_id = row.get("execution_recipe_id")
        if recipe_id is not None and recipe_id not in recipes:
            self.execution_recipe(tx, recipe_id, fp)
            recipes.add(recipe_id)
        return output

    @staticmethod
    def validate_payload(output, row, asset, fp, manifest):
        require(
            type(output.get("format_version")) is int
            and output["format_version"] in (1, 2, 3)
            and row["label_manifest_hash"] == manifest["labels"]["sha256"]
            and len(output["scores"]) == manifest["output_dimension"] == len(manifest["label_data"]),
            "TAG_ARTIFACT_INVALID",
        )
        recipe_id = row.get("execution_recipe_id")
        require((output["format_version"] == 3) == (recipe_id is not None), "TAG_ARTIFACT_INVALID")
        if output["format_version"] == 1:
            require(not ({"input_provenance", "execution_recipe_id"} & output.keys()), "TAG_ARTIFACT_INVALID")
        else:
            require(
                set(output)
                == {
                    "format_version",
                    "asset_sha256",
                    "fingerprint",
                    "label_manifest_hash",
                    "scores",
                    "input_provenance",
                }
                | ({"execution_recipe_id"} if recipe_id is not None else set()),
                "TAG_ARTIFACT_INVALID",
            )
            validate_evidence(output["input_provenance"], asset["sha256"], pixai_compat.input_fingerprint(fp, recipe_id), manifest)
        return output

    def prepare_output(self, asset, fp, m, scores, input_evidence=None, *, execution_recipe_id=None):
        require(
            len(scores) == m["output_dimension"]
            and all(type(v) in (int, float) and math.isfinite(v) for v in scores),
            "PREDICTION_OUTPUT_INVALID",
        )
        if m["output_type"] == "logits":
            scores = [1 / (1 + math.exp(-x)) if x >= 0 else math.exp(x) / (1 + math.exp(x)) for x in scores]
        require(all(0 <= v <= 1 for v in scores), "PREDICTION_OUTPUT_INVALID")
        output = {
            "format_version": 2 if input_evidence is not None else 1,
            "asset_sha256": asset["sha256"],
            "fingerprint": fp,
            "label_manifest_hash": m["labels"]["sha256"],
            "scores": scores,
        }
        if input_evidence is not None:
            output["input_provenance"] = validate_evidence(
                input_evidence, asset["sha256"], pixai_compat.input_fingerprint(fp, execution_recipe_id), m
            )
        if execution_recipe_id is not None:
            require(input_evidence is not None, "MODEL_INPUT_EVIDENCE_INVALID")
            output.update(format_version=3, execution_recipe_id=execution_recipe_id)
        digest = checksum(output)
        encoded, suffix = encode_output(canonical(output).encode("utf-8"))
        relative = f"tag-predictions/{digest}{suffix}"
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix("." + uid() + ".tmp")
        try:
            with tmp.open("xb") as f:
                f.write(encoded)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        row = {
            "prediction_id": uid(),
            "asset_id": asset["asset_id"],
            "asset_sha256": asset["sha256"],
            "fingerprint": fp,
            "output_ref": relative,
            "checksum": digest,
            "label_manifest_hash": m["labels"]["sha256"],
            "created_at": now(),
        }
        if execution_recipe_id is not None:
            row["execution_recipe_id"] = execution_recipe_id
        return row

    def save(self, tx, row):
        recipe_id = row.get("execution_recipe_id")
        if recipe_id is not None:
            self.validated_output(
                tx, row, {"asset_id": row["asset_id"], "sha256": row["asset_sha256"]}, row["fingerprint"]
            )
        old = self.cached(tx, row["asset_sha256"], row["fingerprint"], recipe_id)
        if old:
            return old
        self.repo.insert(tx, "tag_prediction_artifacts", row)
        return row

    def run_record(self, tx, run_id):
        rows = self.repo.rows(tx, "tag_prediction_runs", run_id=run_id)
        require(rows, "NOT_FOUND", status=404)
        row = rows[0]
        checked(row["manifest_json"], row["checksum"])
        return row

    def find_run(self, tx, input_hash):
        rows = self.repo.rows(tx, "tag_prediction_runs", input_hash=input_hash)
        return rows[0] if rows else None

    def create_run(self, tx, row):
        self.repo.insert(tx, "tag_prediction_runs", row)

    def bind_job(self, tx, run_id, job_id):
        self.repo.update(tx, "tag_prediction_runs", {"run_id": run_id}, {"job_id": job_id})

    def run_records(self, tx):
        return self.repo.rows(tx, "tag_prediction_runs")

    def prediction(self, tx, prediction_id):
        rows = self.repo.rows(tx, "tag_prediction_artifacts", prediction_id=prediction_id)
        require(rows, "NOT_FOUND", status=404)
        return rows[0]

    def predictions_for(self, tx, fp):
        # Legacy publication is frozen to the legacy partition. Recipe-aware
        # publication will freeze exact per-asset references instead.
        retired = self.repo.retired_assets(tx)
        return [row for row in self.repo.rows(tx, "tag_prediction_artifacts", fingerprint=fp,
                                             execution_recipe_id=None) if row["asset_id"] not in retired]

    def verify_publication_recipe(self, tx, profile, selected, *, references=None, recipes=None, plans=None):
        aid, fp = selected["asset_id"], profile["fingerprint"]
        ri = selected.get("execution_recipe_id")
        if ri is not None:
            if recipes is None or ri not in recipes:
                self.execution_recipe(tx, ri, fp)
                if recipes is not None:
                    recipes.add(ri)
            if references is None:
                references = [(r["asset_id"], r["run_id"]) for r in self.repo.rows(
                    tx, "tag_run_prediction_refs", prediction_id=selected["prediction_id"]
                )]
            if plans is None:
                plans = {}
            for asset_id, run_id in references:
                if run_id not in plans:
                    runs = self.repo.rows(tx, "tag_prediction_runs", run_id=run_id)
                    require(runs, "NOT_FOUND", status=404)
                    run = runs[0]
                    plan = checked(run["manifest_json"], run["checksum"]).get("device_execution", {})
                    plans[run_id] = (run["profile_id"], tuple(plan.get("recipes", {}).values()))
                pid, allowed = plans[run_id]
                if asset_id == aid and pid == profile["profile_id"] and ri in allowed:
                    break
            else:
                raise PVIError(
                    "TAG_ARTIFACT_INVALID",
                    "Prediction recipe has no matching completed run reference",
                    409,
                )

    def publication_outputs(self, tx, profile, assignments):
        fp = profile["fingerprint"]
        # Preserve the legacy default, but a READY assignment selects an exact
        # artifact ahead of that cache entry, regardless of execution device.
        cleared = {
            row["asset_id"] for row in assignments if row.get("reason_code") == "COLLECTION_PREDICTIONS_CLEARED"
        }
        # A profile created after cleanup has no STALE row. It still must
        # not publish archived loose predictions through the legacy fallback.
        cleared.update(self.repo.collection_cleared_assets(tx))
        outputs = {row["asset_id"]: row for row in self.predictions_for(tx, fp) if row["asset_id"] not in cleared}
        wanted = [(a["asset_id"], a["prediction_id"]) for a in assignments
                  if a["state"] == "READY" and a["prediction_id"]
                  and outputs.get(a["asset_id"], {}).get("prediction_id") != a["prediction_id"]]
        recipes, plans = set(), {}
        for start in range(0, len(wanted), 512):
            batch = wanted[start:start + 512]
            artifacts, refs = self.repo.publication_records(tx, [pid for _, pid in batch])
            for aid, pid in batch:
                selected = artifacts.get(pid)
                require(selected, "NOT_FOUND", status=404)
                require(selected["fingerprint"] == fp and selected["asset_id"] == aid, "TAG_ARTIFACT_INVALID")
                self.verify_publication_recipe(
                    tx, profile, selected, references=refs.get(pid, ()), recipes=recipes, plans=plans
                )
                outputs[aid] = selected
        return list(outputs.values())
