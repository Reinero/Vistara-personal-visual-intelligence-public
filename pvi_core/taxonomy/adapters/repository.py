"""Small owner-scoped SQL adapter. Table access is explicitly allowlisted by each owner."""

from sqlalchemy import bindparam, text

from pvi_core.kernel.tag_types import require


class TagTaxonomyRecords:
    tables = frozenset(
        [
            "tag_source_builds",
            "tag_source_chunks",
            "tag_source_prediction_groups",
            "tag_model_sources",
            "tag_profile_source_links",
            "tag_source_sets",
            "tag_source_active",
            "tag_source_migrations",
            "tag_concepts",
            "tag_user_aliases",
            "tag_review_feedback",
            "tag_correction_events",
            "tag_projections",
            "tag_projection_builds",
            "tag_active",
            "tag_prediction_settings",
            "tag_import_runs",
            "tag_legacy_batches",
            "tag_prediction_assignments",
            "tag_prediction_profiles",
            "tag_raw_observations",
            "tag_vocabularies",
        ]
    )

    def rows(self, tx, table, **filters):
        assert table in self.tables
        assert all(k.isidentifier() for k in filters)
        where = " AND ".join(f"{k}=:{k}" for k in filters)
        return [
            dict(r)
            for r in tx.connection.execute(
                text(f"SELECT * FROM {table}" + (" WHERE " + where if where else "")), filters
            ).mappings()
        ]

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

    def projection_header(self, tx, projection_id):
        row = (
            tx.connection.execute(
                text(
                    "SELECT projection_id,profile_id,taxonomy_revision,prediction_revision,checksum,created_at,format_version,source_set_id FROM tag_projections WHERE projection_id=:id"
                ),
                {"id": projection_id},
            )
            .mappings()
            .first()
        )
        return dict(row) if row else None

    def source_input_pages(self, tx, build_id):
        return tx.connection.execute(
            text("SELECT ordinal,data_json FROM tag_source_input_pages WHERE build_id=:id ORDER BY ordinal"),
            {"id": build_id},
        )

    def insert_source_input_pages(self, tx, build_id, pages):
        if pages:
            tx.connection.execute(
                text(
                    "INSERT INTO tag_source_input_pages(build_id,ordinal,data_json) VALUES(:id,:ordinal,:data)"
                ),
                [{"id": build_id, "ordinal": ordinal, "data": page} for ordinal, page in enumerate(pages)],
            )

    def read_integrity(self, tx):
        value = tx.connection.execute(
            text("SELECT revision FROM tag_read_integrity WHERE singleton=1")
        ).scalar_one_or_none()
        require(type(value) is int and value >= 0, "TAG_ARTIFACT_INVALID")
        return value

    def assignment_integrity(self, tx, profile_id):
        return tx.connection.execute(
            text("SELECT COALESCE((SELECT revision FROM tag_assignment_integrity WHERE profile_id=:id),0)"),
            {"id": profile_id},
        ).scalar_one()

    def observations_by_ids(self, tx, ids):
        assert len(ids) <= 500
        statement = text("SELECT * FROM tag_raw_observations WHERE observation_id IN :ids").bindparams(
            bindparam("ids", expanding=True)
        )
        return {
            r["observation_id"]: dict(r) for r in tx.connection.execute(statement, {"ids": ids}).mappings()
        }

    def insert_observations(self, tx, observations):
        if observations:
            columns = tuple(observations[0])
            assert all(column.isidentifier() for column in columns)
            placeholders = ",".join(f":{column}" for column in columns)
            tx.connection.execute(
                text(f"INSERT INTO tag_raw_observations ({','.join(columns)}) VALUES ({placeholders})"),
                observations,
            )

    def delete_source_chunks(self, tx, ids):
        for identity in ids:
            tx.connection.execute(text("DELETE FROM tag_source_chunks WHERE chunk_id=:id"), {"id": identity})
