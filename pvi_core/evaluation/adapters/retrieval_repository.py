"""Evaluation-owned persistence for sealed retrieval plans."""

from pvi_core.evaluation.adapters.annotation_repository import AnnotationRepository


class RetrievalRepository(AnnotationRepository):
    def table(self, name):
        assert name in {
            "batches",
            "plans",
            "batch_uses",
            "material_uses",
            "query_purposes",
            "project_links",
            "exposure_conflicts",
            "query_reviews",
            "collection_state",
            "consumptions",
            "execution_runs",
        }
        return "retrieval_" + name
