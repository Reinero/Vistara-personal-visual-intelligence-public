"""M2-A governance: immutable draft profiles, coverage, unreviewed imports."""

import json
import math
from pathlib import Path

from pvi_core.kernel.tag_types import canonical, checked, checksum, require
from pvi_core.kernel.types import PVIError, now, uid
from pvi_core.taxonomy.model_sources import ModelSources


class TagTaxonomy:
    def __init__(self, store, repo, enabled=False, legacy_reader=None):
        self.store, self.repo, self.enabled = store, repo, enabled
        self.legacy_reader = legacy_reader
        self.sources = ModelSources(store, repo)

    def available(self):
        require(self.enabled, "CAPABILITY_DISABLED", "标签模块未启用", 503)

    def vocabulary(self, tx, version):
        rows = self.repo.rows(tx, "tag_vocabularies", version=version)
        require(rows, "NOT_FOUND", status=404)
        return checked(rows[0]["data_json"], rows[0]["checksum"])

    def register_vocabulary_data(self, tx, data):
        require(
            set(data) == {"format_version", "version", "namespace", "label_manifest_hash", "mappings"}
            and data["format_version"] == 1,
            "VOCABULARY_MISMATCH",
        )
        require(
            all(
                isinstance(data[k], str) and 0 < len(data[k]) <= 128
                for k in ("version", "namespace", "label_manifest_hash")
            ),
            "VOCABULARY_MISMATCH",
        )
        require(
            isinstance(data["mappings"], dict)
            and all(isinstance(k, str) and isinstance(v, str) for k, v in data["mappings"].items()),
            "VOCABULARY_MISMATCH",
        )
        for cid in data["mappings"].values():
            require(self.repo.rows(tx, "tag_concepts", concept_id=cid), "UNKNOWN_CONCEPT", status=400)
        old = self.repo.rows(tx, "tag_vocabularies", version=data["version"])
        if old:
            require(old[0]["checksum"] == checksum(data), "VOCABULARY_MISMATCH")
        else:
            self.repo.insert(
                tx,
                "tag_vocabularies",
                {
                    "version": data["version"],
                    "data_json": canonical(data),
                    "checksum": checksum(data),
                    "created_at": now(),
                },
            )
        return {"version": data["version"], "checksum": checksum(data)}

    def register_vocabulary(self, path):
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            with self.store.write() as tx:
                return self.register_vocabulary_data(tx, data)
        except (ValueError, TypeError, OSError, KeyError) as e:
            raise PVIError("VOCABULARY_MISMATCH", "词汇包格式无效", 422) from e

    def create_profile(self, tx, data, manifest):
        self.available()
        v = self.vocabulary(tx, data["vocabulary_pack_version"])
        require(v["label_manifest_hash"] == manifest["labels"]["sha256"], "VOCABULARY_MISMATCH")
        require(set(v["mappings"]) <= {r["label_id"] for r in manifest["label_data"]}, "VOCABULARY_MISMATCH")
        policy = data["policy"]
        categories = {r["category"] for r in manifest["label_data"]}
        require(
            isinstance(policy, dict)
            and set(policy) == {"thresholds", "enabled_categories", "mutual_exclusions", "margin"},
            "INVALID_PREDICTION_POLICY",
            status=422,
        )
        require(
            isinstance(policy["thresholds"], dict)
            and set(policy["thresholds"]) == categories
            and all(
                type(x) in (int, float) and math.isfinite(x) and 0 <= x <= 1
                for x in policy["thresholds"].values()
            ),
            "INVALID_PREDICTION_POLICY",
            status=422,
        )
        require(
            isinstance(policy["enabled_categories"], list)
            and all(isinstance(category, str) for category in policy["enabled_categories"])
            and len(set(policy["enabled_categories"])) == len(policy["enabled_categories"])
            and set(policy["enabled_categories"]) <= categories
            and not set(policy["enabled_categories"]) & {"artist", "meta", "provenance"},
            "INVALID_PREDICTION_POLICY",
            status=422,
        )
        require(
            isinstance(policy["mutual_exclusions"], list)
            and all(
                isinstance(group, list)
                and len(group) >= 2
                and all(isinstance(lid, str) for lid in group)
                and len(set(group)) == len(group)
                and set(group) <= {r["label_id"] for r in manifest["label_data"]}
                for group in policy["mutual_exclusions"]
            )
            and type(policy["margin"]) in (int, float)
            and math.isfinite(policy["margin"])
            and 0 <= policy["margin"] <= 1,
            "INVALID_PREDICTION_POLICY",
            "互斥策略必须使用本模型稳定label_id",
            422,
        )
        # The mapped identity must not bypass the raw-category policy.
        for label in manifest["label_data"]:
            cid = v["mappings"].get(label["label_id"])
            if cid and label["category"] in policy["enabled_categories"]:
                concept = self.repo.rows(tx, "tag_concepts", concept_id=cid)[0]
                require(
                    concept["type"] not in {"artist", "meta"},
                    "VOCABULARY_MISMATCH",
                    "当前预测策略不允许通过词汇映射启用作者或元身份",
                )
        row = {
            "profile_id": uid(),
            "fingerprint": data["tagger_fingerprint"],
            "vocabulary_version": data["vocabulary_pack_version"],
            "policy_json": canonical(policy),
            "checksum": checksum(policy),
            "created_at": now(),
        }
        self.repo.insert(tx, "tag_prediction_profiles", row)
        self.sources.bind(tx, row["profile_id"], row["fingerprint"], manifest, data.get("model_source_id"))
        return self.profile(tx, row["profile_id"])

    def profile(self, tx, pid):
        self.available()
        rows = self.repo.rows(tx, "tag_prediction_profiles", profile_id=pid)
        require(rows, "NOT_FOUND", status=404)
        r = rows[0]
        activity = self.sources.activity(tx, pid)
        return {k: v for k, v in r.items() if k != "policy_json"} | {
            "model_source_id": self.sources.profile_source(tx, pid, r["fingerprint"]),
            "policy": checked(r["policy_json"], r["checksum"]),
            **activity,
            "activation_available": True,
        }

    def assignment(self, tx, pid, aid, state, reason=None, prediction_id=None):
        key = {"profile_id": pid, "asset_id": aid}
        old = self.repo.rows(tx, "tag_prediction_assignments", **key)
        values = {
            "state": state,
            "reason_code": reason,
            "prediction_id": prediction_id,
            "revision": old[0]["revision"] + 1 if old else 1,
        }
        if old:
            self.repo.update(tx, "tag_prediction_assignments", key, values)
        else:
            self.repo.insert(tx, "tag_prediction_assignments", {**key, **values})

    def import_tags(self, tx, asset, payload, tags):
        digest = checksum(payload)
        version = "legacy-xmp-iptc-v1"
        old = self.repo.rows(
            tx,
            "tag_legacy_batches",
            asset_sha256=asset["sha256"],
            payload_hash=digest,
            importer_version=version,
        )
        if old:
            return old[0]["batch_id"]
        previous = self.repo.rows(tx, "tag_legacy_batches", asset_id=asset["asset_id"])
        referenced = {r["previous_batch_id"] for r in previous}
        heads = [r for r in previous if r["batch_id"] not in referenced]
        require(len(heads) <= 1, "LEGACY_HISTORY_INVALID")
        bid = uid()
        stamp = now()
        self.repo.insert(
            tx,
            "tag_legacy_batches",
            {
                "batch_id": bid,
                "asset_id": asset["asset_id"],
                "asset_sha256": asset["sha256"],
                "payload_hash": digest,
                "payload_json": canonical(payload),
                "importer_version": version,
                "previous_batch_id": heads[0]["batch_id"] if heads else None,
                "created_at": stamp,
            },
        )
        for tag in sorted(set(tags)):
            self.repo.insert(
                tx,
                "tag_raw_observations",
                {
                    "observation_id": uid(),
                    "asset_id": asset["asset_id"],
                    "import_batch_id": bid,
                    "raw_tag": tag,
                    "raw_category": "unknown",
                    "origin_kind": "USER_IMPORT",
                    "review_status": "UNREVIEWED",
                    "source_unknown": 1,
                    "observed_at": stamp,
                },
            )
        self.store.audit(tx, "tags.legacy.import", bid, {"asset_id": asset["asset_id"], "count": len(tags)})
        return bid

    def run_record(self, tx, run_id):
        rows = self.repo.rows(tx, "tag_import_runs", run_id=run_id)
        require(rows, "NOT_FOUND", status=404)
        row = rows[0]
        checked(row["manifest_json"], row["checksum"])
        return row

    def find_run(self, tx, input_hash):
        rows = self.repo.rows(tx, "tag_import_runs", input_hash=input_hash)
        return rows[0] if rows else None

    def create_run(self, tx, row):
        self.repo.insert(tx, "tag_import_runs", row)

    def bind_job(self, tx, run_id, job_id):
        self.repo.update(tx, "tag_import_runs", {"run_id": run_id}, {"job_id": job_id})

    def run_records(self, tx):
        return self.repo.rows(tx, "tag_import_runs")

    def vocabularies(self, tx):
        return [self.vocabulary(tx, r["version"]) for r in self.repo.rows(tx, "tag_vocabularies")]

    def profiles(self, tx):
        return [self.profile(tx, r["profile_id"]) for r in self.repo.rows(tx, "tag_prediction_profiles")]

    def observations(self, tx, aid, sha):
        result = []
        for batch in self.repo.rows(tx, "tag_legacy_batches", asset_id=aid):
            require(batch["asset_sha256"] == sha, "TAG_ARTIFACT_INVALID")
            payload = checked(batch["payload_json"], batch["payload_hash"], list)
            require(self.legacy_reader is not None, "TAG_ARTIFACT_INVALID")
            expected = self.legacy_reader(payload)
            rows = self.repo.rows(tx, "tag_raw_observations", import_batch_id=batch["batch_id"])
            require(
                all(
                    r["asset_id"] == aid
                    and r["origin_kind"] == "USER_IMPORT"
                    and r["review_status"] == "UNREVIEWED"
                    for r in rows
                )
                and {r["raw_tag"] for r in rows} == expected,
                "TAG_ARTIFACT_INVALID",
            )
            result.extend(rows)
        return sorted(result, key=lambda r: (r["observed_at"], r["observation_id"]))

    def assignment_view(self, tx, pid, aid):
        return self.repo.rows(tx, "tag_prediction_assignments", profile_id=pid, asset_id=aid)

    def assignment_records(self, tx, pid):
        return self.repo.rows(tx, "tag_prediction_assignments", profile_id=pid)
