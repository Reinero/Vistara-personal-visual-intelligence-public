"""Evaluation's persistent purpose guard, including retired development queries."""

from pvi_core.evaluation.annotation import digest
from pvi_core.evaluation.annotation_service import require
from pvi_core.evaluation.retrieval_plans import normalized
from pvi_core.kernel.types import now


def material_keys(queries):
    return {
        digest({kind: normalized(str(q[field]))})
        for q in queries
        for kind, field in (("query_text", "text"), ("intent", "intent_id"))
    }


class QueryPurpose:
    def __init__(self, repo, annotations):
        self.repo, self.a = repo, annotations

    def check(self, tx, queries, purpose):
        for key in material_keys(queries):
            rows = self.repo.rows(tx, "query_purposes", material_key=key)
            require(
                purpose != "TEST" or not self.repo.rows(tx, "exposure_conflicts", material_key=key),
                "TEST_MATERIAL_EXPOSED",
                "后续发现材料已在历史实验中曝光",
            )
            require(
                not rows or rows[0]["purpose"] == purpose,
                "TEST_MATERIAL_EXPOSED" if purpose == "TEST" else "QUERY_PURPOSE_CONFLICT",
                "查询或同意图已有其他用途，不能改变历史用途",
            )

    def check_development_text(self, tx, text):
        key = digest({"query_text": normalized(text)})
        rows = self.repo.rows(tx, "query_purposes", material_key=key)
        require(
            not rows or rows[0]["purpose"] == "DEVELOPMENT",
            "QUERY_PURPOSE_CONFLICT",
            "封存查询不能通过普通搜索查看结果",
        )
        return bool(rows)

    def development_text(self, tx, text):
        key = digest({"query_text": normalized(text)})
        rows = self.repo.rows(tx, "query_purposes", material_key=key)
        require(
            not rows or rows[0]["purpose"] == "DEVELOPMENT",
            "QUERY_PURPOSE_CONFLICT",
            "封存查询不能通过普通搜索查看候选排名",
        )
        if not rows:
            self.repo.insert(
                tx,
                "query_purposes",
                {
                    "material_key": key,
                    "purpose": "DEVELOPMENT",
                    "origin": "development-search",
                    "created_at": now(),
                },
            )

    def record(self, tx, queries, purpose="DEVELOPMENT", origin="annotation"):
        self.check(tx, queries, purpose)
        for key in material_keys(queries):
            if not self.repo.rows(tx, "query_purposes", material_key=key):
                self.repo.insert(
                    tx,
                    "query_purposes",
                    {"material_key": key, "purpose": purpose, "origin": origin, "created_at": now()},
                )

    def record_historical(self, tx, queries, origin):
        # Historical evidence is retained even if a batch was registered earlier.
        for query in queries:
            for key in material_keys([query]):
                rows = self.repo.rows(tx, "query_purposes", material_key=key)
                if rows and rows[0]["purpose"] == "TEST":
                    if not self.repo.rows(tx, "exposure_conflicts", material_key=key):
                        self.repo.insert(
                            tx,
                            "exposure_conflicts",
                            {"material_key": key, "origin": origin, "created_at": now()},
                        )
                elif not rows:
                    self.repo.insert(
                        tx,
                        "query_purposes",
                        {
                            "material_key": key,
                            "purpose": "DEVELOPMENT",
                            "origin": origin,
                            "created_at": now(),
                        },
                    )

    def check_development_history(self, tx, queries):
        # Check configured templates as well as durable retired/source history.
        historic = []
        import json

        projects = self.a.repo.rows(tx, "projects", purpose="DEVELOPMENT")
        for p in projects:
            historic.extend(self.a.repo.rows(tx, "queries", project_id=p["project_id"]))
            historic.extend(json.loads(p["source_json"]).get("queries", []))
        for template in self.a.templates.values():
            historic.extend(q for q in template["queries"] if q.get("split", "development") == "development")
        require(
            not (material_keys(queries) & material_keys(historic)),
            "TEST_MATERIAL_EXPOSED",
            "材料已在开发模板中出现，不能登记为封存测试",
        )
        self.check(tx, queries, "TEST")
