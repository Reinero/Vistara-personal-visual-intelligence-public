"""Identity-only protection, independent of evaluation UI/compute capability switches."""

import json

from sqlalchemy import text

from pvi_core.evaluation.annotation import digest
from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError


class ProtectedAssets:
    def blocked(self, tx, assets):
        try:
            protected = set()

            def add(items):
                require(isinstance(items, list), "PROTECTION_UNAVAILABLE")
                for item in items:
                    value = item.get("sha256", item.get("asset_sha256"))
                    require(
                        isinstance(value, str)
                        and len(value) == 64
                        and all(c in "0123456789abcdef" for c in value),
                        "PROTECTION_UNAVAILABLE",
                    )
                    protected.add(value)

            batches = {}
            for row in tx.connection.execute(
                text("SELECT batch_id,manifest_json,checksum FROM retrieval_batches")
            ).mappings():
                data = json.loads(row["manifest_json"])
                require(digest(data) == row["checksum"], "PROTECTION_UNAVAILABLE")
                add(data["assets"])
                batches[row["batch_id"]] = data["assets"]
            for row in tx.connection.execute(
                text("SELECT project_id,source_json,pool_hash FROM annotation_projects WHERE purpose='TEST'")
            ).mappings():
                data = json.loads(row["source_json"])
                pool = [
                    dict(a)
                    for a in tx.connection.execute(
                        text(
                            "SELECT asset_id,asset_sha256 AS sha256 FROM annotation_project_assets "
                            "WHERE project_id=:p ORDER BY ordinal"
                        ),
                        {"p": row["project_id"]},
                    ).mappings()
                ]
                add(pool)
                if "plan_id" in data:
                    # C02 source_json contains a plan reference, not an inline asset list.
                    bid = tx.connection.execute(
                        text("""SELECT p.batch_id FROM retrieval_plans p
                      JOIN retrieval_project_links l USING(plan_id)
                      WHERE p.plan_id=:p AND l.project_id=:a"""),
                        {"p": data["plan_id"], "a": row["project_id"]},
                    ).scalar()
                    require(
                        bid in batches and pool == batches[bid] and digest(pool) == row["pool_hash"],
                        "PROTECTION_UNAVAILABLE",
                    )
                else:
                    # Preserve explicitly frozen legacy TEST pools; unknown shapes fail closed.
                    add(data["assets"])
                    require(
                        pool == data["assets"] and digest(pool) == row["pool_hash"], "PROTECTION_UNAVAILABLE"
                    )
            return {a["asset_id"] for a in assets if a["sha256"] in protected}
        except Exception as exc:
            raise PVIError("PROTECTION_UNAVAILABLE", "无法核验评测身份，标签处理保持关闭", 503) from exc
