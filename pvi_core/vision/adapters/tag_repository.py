"""Small owner-scoped SQL adapter. Table access is explicitly allowlisted by each owner."""

import json

from sqlalchemy import text


class TagVisionRecords:
    tables = frozenset(
        [
            "tag_prediction_artifacts",
            "tag_prediction_runs",
            "tagger_manifests",
            "tag_execution_recipes",
            "tag_run_device_state",
            "tag_run_prediction_refs",
        ]
    )

    def current_asset_id(self, tx, sha):
        return tx.connection.execute(
            text("SELECT asset_id FROM assets WHERE sha256=:sha AND retired_at IS NULL"), {"sha": sha}
        ).scalar()

    def collection_cleared_assets(self, tx):
        return set(tx.connection.execute(text("""
            SELECT substr(name,13) FROM app_state WHERE name GLOB 'tag-cleanup:*'
        """)).scalars())

    def retired_assets(self, tx):
        return set(tx.connection.execute(text("SELECT asset_id FROM assets WHERE retired_at IS NOT NULL")).scalars())

    def publication_records(self, tx, ids):
        """Fetch selected artifacts and their provenance without repeating large run manifests."""
        keys = (json.dumps(ids),)
        outputs = {}
        for row in tx.connection.exec_driver_sql("""
            SELECT * FROM tag_prediction_artifacts WHERE prediction_id IN (SELECT value FROM json_each(?))
        """, keys).mappings():
            item = dict(row)
            if item["execution_recipe_id"] is None:
                del item["execution_recipe_id"]
            outputs[item["prediction_id"]] = item
        refs = {}
        for pid, aid, rid in tx.connection.exec_driver_sql("""
            SELECT prediction_id,asset_id,run_id FROM tag_run_prediction_refs
            WHERE prediction_id IN (SELECT value FROM json_each(?))
        """, keys):
            refs.setdefault(pid, []).append((aid, rid))
        return outputs, refs

    def rows(self, tx, table, **filters):
        assert table in self.tables
        assert all(k.isidentifier() for k in filters)
        where = " AND ".join(f"{k} IS NULL" if value is None else f"{k}=:{k}" for k, value in filters.items())
        rows = [
            dict(r)
            for r in tx.connection.execute(
                text(f"SELECT * FROM {table}" + (" WHERE " + where if where else "")), filters
            ).mappings()
        ]
        if table == "tag_prediction_artifacts":
            for row in rows:
                if row.get("execution_recipe_id") is None:
                    row.pop("execution_recipe_id", None)
        return rows

    def insert(self, tx, table, row):
        assert table in self.tables and all(k.isidentifier() for k in row)
        tx.connection.execute(
            text(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join(':' + k for k in row)})"), row
        )

    def update(self, tx, table, key, row):
        assert table in self.tables and key and all(k.isidentifier() for k in {*key, *row})
        tx.connection.execute(
            text(
                f"UPDATE {table} SET "
                + ",".join(f"{k}=:{k}" for k in row)
                + " WHERE "
                + " AND ".join(f"{k}=:key_{k}" for k in key)
            ),
            {**row, **{"key_" + k: v for k, v in key.items()}},
        )
