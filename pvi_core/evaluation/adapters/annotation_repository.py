"""SQL owned by evaluation; service never receives SQL strings."""

from sqlalchemy import text

TABLES = {"projects", "project_assets", "queries", "items", "events", "issues", "issue_comments", "positions"}
TABLES |= {
    "cluster_versions",
    "cluster_members",
    "cluster_state",
    "pair_reviews",
    "snapshots",
    "ranking_runs",
    "reports",
}


class AnnotationRepository:
    def table(self, name):
        assert name in TABLES
        if name == "reports":
            return "evaluation_reports"
        return "annotation_" + name

    def rows(self, tx, name, **filters):
        clauses = " AND ".join(f"{k}=:{k}" for k in filters) or "1=1"
        return [
            dict(r)
            for r in tx.connection.execute(
                text(f"SELECT * FROM {self.table(name)} WHERE {clauses}"), filters
            ).mappings()
        ]

    def insert(self, tx, name, values):
        columns = ",".join(values)
        tx.connection.execute(
            text(f"INSERT INTO {self.table(name)} ({columns}) VALUES ({','.join(':' + k for k in values)})"),
            values,
        )

    def update(self, tx, name, filters, values):
        where = " AND ".join(f"{k}=:w_{k}" for k in filters)
        tx.connection.execute(
            text(f"UPDATE {self.table(name)} SET {','.join(k + '=:' + k for k in values)} WHERE {where}"),
            {**values, **{"w_" + k: v for k, v in filters.items()}},
        )

    def item_rows(self, tx, project_id):
        return [
            dict(r)
            for r in tx.connection.execute(
                text("""SELECT i.*,q.review_status,q.retired,q.text AS query_text,
          q.ordinal AS query_ordinal,e.decision,e.grade,e.skip_reason,e.preview_kind
          FROM annotation_items i JOIN annotation_queries q USING(query_version)
          LEFT JOIN annotation_events e ON e.event_id=i.current_effective_event_id
          WHERE i.project_id=:p AND q.retired=0 ORDER BY q.ordinal,i.ordinal,i.item_id"""),
                {"p": project_id},
            ).mappings()
        ]
