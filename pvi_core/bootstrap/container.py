import json
import os
from dataclasses import dataclass
from threading import RLock

from pvi_core.assets.adapters.batch_repository import BatchRecords
from pvi_core.assets.adapters.files import LocalImageFiles
from pvi_core.assets.adapters.repository import SQLAssets
from pvi_core.assets.adapters.scope_files import ScopeFiles
from pvi_core.assets.adapters.scope_repository import ScopeRecords
from pvi_core.assets.adapters.selection_repository import SelectionRecords
from pvi_core.assets.application.batches import OrganizationBatches
from pvi_core.assets.application.renditions import RenditionPreparation
from pvi_core.assets.application.scopes import ScopePreparations
from pvi_core.assets.application.selections import FixedSelections
from pvi_core.assets.application.service import Assets
from pvi_core.collections.adapters.manual_batch_repository import ManualMemberRecords
from pvi_core.collections.adapters.manual_repository import ManualAlbumRecords
from pvi_core.collections.adapters.repository import AlbumRecords
from pvi_core.collections.manual_batch_service import ManualMemberBatches
from pvi_core.collections.manual_service import ManualAlbums
from pvi_core.collections.service import Collections
from pvi_core.evaluation.adapters.annotation_repository import AnnotationRepository
from pvi_core.evaluation.adapters.retrieval_repository import RetrievalRepository
from pvi_core.evaluation.annotation_service import Annotations
from pvi_core.evaluation.protected_assets import ProtectedAssets
from pvi_core.evaluation.query_purpose import QueryPurpose
from pvi_core.evaluation.retrieval_plans import RetrievalPlans
from pvi_core.evaluation.sealed_access import SealedAccess
from pvi_core.evaluation.sealed_execution import SealedExecution
from pvi_core.evaluation.workbench import EvaluationWorkbench
from pvi_core.jobs.adapters.repository import SQLJobs
from pvi_core.platform.adapters.database import Database
from pvi_core.platform.config import Settings
from pvi_core.search.adapters.repository import SQLIndexes
from pvi_core.search.application import SearchService
from pvi_core.taxonomy.adapters.repository import TagTaxonomyRecords
from pvi_core.taxonomy.governance import TagGovernance
from pvi_core.taxonomy.tagging import TagTaxonomy
from pvi_core.vision.adapters.repository import VectorCache
from pvi_core.vision.adapters.tag_repository import TagVisionRecords
from pvi_core.vision.tagging import TaggerRegistry
from pvi_core.workflows.collections import AlbumWorkflows
from pvi_core.workflows.evaluation import EvaluationWorkflows
from pvi_core.workflows.hybrid import HybridSearch
from pvi_core.workflows.indexing import IndexWorkflows
from pvi_core.workflows.ingest import LibraryWorkflows
from pvi_core.workflows.ingest_tagging import IngestTagging
from pvi_core.workflows.scoped_ingest import ScopedIngest
from pvi_core.workflows.sealed_execution import SealedExecutionWorkflow
from pvi_core.workflows.source_sets import SourceSetWorkflows
from pvi_core.workflows.tag_projection import TagProjectionWorkflows
from pvi_core.workflows.tag_review import TagReview
from pvi_core.workflows.tagging import TaggingWorkflows


@dataclass
class Container:
    settings: Settings
    store: Database
    assets: Assets
    jobs: SQLJobs
    workflows: LibraryWorkflows
    search: SearchService
    indexing: IndexWorkflows | None
    annotations: Annotations
    evaluation: EvaluationWorkbench
    evaluation_workflows: EvaluationWorkflows
    retrieval_plans: RetrievalPlans
    sealed_access: SealedAccess
    sealed_execution: SealedExecution
    sealed_workflow: SealedExecutionWorkflow
    taggers: TaggerRegistry
    tags: TagTaxonomy
    tagging: TaggingWorkflows
    tag_governance: TagGovernance
    tag_projection: TagProjectionWorkflows
    collections: Collections
    albums: AlbumWorkflows
    hybrid: HybridSearch
    tag_review: TagReview
    source_sets: SourceSetWorkflows
    scopes: ScopePreparations
    scoped_ingest: ScopedIngest
    ingest_tagging: IngestTagging
    selections: FixedSelections
    organization_batches: OrganizationBatches
    manual_albums: ManualAlbums
    manual_member_batches: ManualMemberBatches
    renditions: RenditionPreparation


def build(settings: Settings, initialize=False, allow_old=False, encoder_factory=None, tagger_factory=None,
          *, isolated_model_child=False):
    store = Database(settings.data_dir)
    if initialize:
        for name in ("db", "thumbnails", "staging", "runtime", "config"):
            (settings.data_dir / name).mkdir(parents=True, exist_ok=True)
        store.initialize()
    store.check_schema(allow_old=allow_old)
    assets = Assets(
        store,
        SQLAssets(store),
        image_files(settings, store),
    )
    jobs = SQLJobs(store, settings.jobs.lease_seconds, settings.jobs.max_attempts,
                   interactive_aging_seconds=settings.jobs.interactive_aging_seconds)
    jobs.max_pixels = settings.images.max_pixels
    jobs.ingest_limit = assets.ingest_source_budget()["limit_bytes"]
    cached = {}
    encoder_lock = RLock()

    def local_encoder(path):
        if not settings.modules.vision:
            from pvi_core.kernel.types import PVIError

            raise PVIError("ENCODER_NOT_READY", "Vision module is disabled", 503)
        with encoder_lock:
            if path not in cached:
                from pvi_core.vision.adapters.transformers_encoder import TransformersEncoder

                model = TransformersEncoder(path, settings.encoder.device, settings.encoder.cpu_threads)
                cached.clear()
                cached[path] = model
            return cached[path]

    factory = encoder_factory or local_encoder
    search = SearchService(
        store, assets, SQLIndexes(store), factory, settings.data_dir, settings.modules.vision
    )
    indexing = (
        IndexWorkflows(
            store,
            assets,
            jobs,
            VectorCache(store, settings.data_dir),
            search,
            lambda: factory(settings.encoder.weights_path),
            settings.encoder.batch_size,
        )
        if settings.modules.vision
        else None
    )
    template_path = settings.data_dir / "config" / "annotation-templates.json"
    templates = (
        json.loads(template_path.read_text(encoding="utf-8"))
        if template_path.exists() and settings.modules.evaluation_annotation
        else {}
    )
    annotations = Annotations(
        store, AnnotationRepository(), assets, jobs, settings.modules.evaluation_annotation, templates
    )
    evaluation = EvaluationWorkbench(annotations, store, assets, jobs, settings.modules.evaluation_compute)
    annotations.on_prepared = evaluation.initialize
    annotations.on_report_available = evaluation.report_available
    retrieval_plans = RetrievalPlans(
        RetrievalRepository(),
        annotations,
        settings.modules.evaluation_compute,
        settings.modules.evaluation_sealed_execution,
    )
    governance = QueryPurpose(retrieval_plans.repo, annotations)
    retrieval_plans.governance = governance
    annotations.on_development_queries = governance.record
    if not allow_old:
        with store.write() as tx:
            for template in templates.values():
                governance.record_historical(
                    tx,
                    [q for q in template["queries"] if q.get("split", "development") == "development"],
                    "configured-development-template",
                )

    def template_allowed(queries):
        from pvi_core.kernel.types import PVIError

        try:
            with store.read() as tx:
                governance.check(tx, queries, "DEVELOPMENT")
            return True
        except PVIError:
            return False

    annotations.on_template_check = template_allowed
    sources_path = settings.data_dir / "config" / "retrieval-sources.json"
    sources = json.loads(sources_path.read_text(encoding="utf-8")) if sources_path.exists() else {}
    sealed_access = SealedAccess(retrieval_plans, evaluation, governance, sources)
    evaluation_workflows = EvaluationWorkflows(evaluation, search, store, jobs, retrieval_plans)
    sealed_execution = SealedExecution(sealed_access, jobs, settings.modules.evaluation_sealed_execution)
    sealed_workflow = SealedExecutionWorkflow(sealed_execution, search, store, jobs)
    taggers = TaggerRegistry(store, TagVisionRecords(), settings.data_dir)
    tags = TagTaxonomy(store, TagTaxonomyRecords(), settings.modules.taxonomy, assets.replay_legacy_metadata)

    from pvi_core.vision.adapters.input_cache import ModelInputCache
    from pvi_core.vision.device_policy import plan_execution

    model_inputs = ModelInputCache(settings.data_dir, **settings.model_inputs.model_dump())
    model_processes = None
    if tagger_factory is None and not isolated_model_child:
        from pvi_core.vision.model_process import ModelProcesses, managed_pixai

        if settings.model_processes.enabled or (os.name == "nt" and managed_pixai()):
            model_processes = ModelProcesses(settings, store=store, taggers=taggers)

    def local_tagger(manifest, *, execution_recipe=None):
        options = {"input_cache": model_inputs}
        if execution_recipe is not None:
            options["execution_recipe"] = execution_recipe
        if manifest["adapter_id"] == "pixai-local-v1":
            from pvi_core.vision.adapters.pixai_tagger import PixaiTagger

            return PixaiTagger(manifest, **options)
        from pvi_core.vision.adapters.onnx_tagger import OnnxTagger

        return OnnxTagger(manifest, **options)

    from importlib.util import find_spec

    def runtime_check(manifest):
        from pvi_core.kernel.tag_types import require

        packages = (
            ("torch", "torchvision", "timm", "transformers", "safetensors")
            if manifest["adapter_id"] == "pixai-local-v1"
            else ("onnxruntime",)
        )
        require(
            all(find_spec(p) is not None for p in packages),
            "PREDICTOR_UNAVAILABLE",
            "模型运行依赖未安装",
            503,
        )

    tagging = TaggingWorkflows(
        store,
        assets,
        jobs,
        taggers,
        tags,
        settings.data_dir,
        settings.modules.vision_tagger,
        tagger_factory or local_tagger,
        model_processes is not None
        or tagger_factory is not None
        or find_spec("onnxruntime") is not None
        or all(
            find_spec(p) is not None for p in ("torch", "torchvision", "timm", "transformers", "safetensors")
        ),
        None if tagger_factory else lambda manifest: (
            None if model_processes and model_processes.applies(manifest) else runtime_check(manifest)
        ),
        None if tagger_factory else lambda manifest: (
            model_processes.plan(manifest) if model_processes and model_processes.applies(manifest)
            else plan_execution(settings.model_device_policy, manifest, wd_allow_mixed_cuda=settings.wd_allow_mixed_cuda)
        ),
    )
    tagging.model_processes = model_processes
    tag_governance = TagGovernance(tags)
    tag_projection = TagProjectionWorkflows(store, assets, jobs, taggers, tags, tag_governance, tagging)
    source_sets = SourceSetWorkflows(store, assets, jobs, taggers, tags, tag_governance, tagging)
    source_sets.pub.initialization_commit_guard = source_sets.validate_context
    tag_governance.source_publications = source_sets.pub
    tag_projection.source_sets = source_sets
    tagging.on_publish = tag_projection.incremental
    tag_projection.query_guard = evaluation_workflows.check_development_search
    collections = Collections(store, AlbumRecords(), settings.modules.collections)
    albums = AlbumWorkflows(
        store,
        collections,
        assets,
        tag_governance,
        tag_projection,
        evaluation_workflows.record_development_searches,
    )
    hybrid = HybridSearch(
        store, search, tag_projection, tag_governance, evaluation_workflows.record_development_searches
    )
    scopes = ScopePreparations(
        store, assets, jobs, ScopeRecords(), ScopeFiles(assets.files), settings.data_dir, settings.images
    )
    scoped_ingest = ScopedIngest(store, assets, scopes, jobs, tag_governance)
    ingest_tagging = IngestTagging(
        store, assets, scopes, scoped_ingest, source_sets, tag_projection, ProtectedAssets()
    )
    scoped_ingest.scope_tags = ingest_tagging
    tagging.scope_asset_guard = ingest_tagging.asset_guard
    tag_projection.scope_publication_mode = ingest_tagging.publication_mode
    tag_governance.scope_build_guard = ingest_tagging.build_guard
    source_sets.pub.scope_build_guard = ingest_tagging.build_guard
    from pvi_core.workflows.manual_tag_completion import guard_publication
    source_sets.pub.manual_review_guard = lambda tx, frozen: guard_publication(ingest_tagging, tx, frozen)
    scopes.enqueue_batch = scoped_ingest.queue
    tag_projection.scope_guard = scoped_ingest.guard_auto_enable
    source_sets.scope_guard = scoped_ingest.guard_auto_enable
    selections = FixedSelections(store, assets, jobs, SelectionRecords())
    organization_batches = OrganizationBatches(
        store, assets, jobs, selections, BatchRecords(selections.claim_selection)
    )
    manual_albums = ManualAlbums(
        store, assets, ManualAlbumRecords(store), lambda: settings.modules.collections
    )
    manual_batches = ManualMemberBatches(
        store,
        assets,
        jobs,
        selections,
        manual_albums,
        ManualMemberRecords(),
        lambda: settings.modules.collections,
    )
    selections.owner_validators["assets.organization"] = organization_batches.records.batch
    selections.owner_validators["collections.manual_members"] = manual_batches.records.batch
    selections.member_source = manual_albums.freeze_removal
    selections.member_context = manual_albums.selection_context
    selections.member_enabled = lambda: settings.modules.collections
    return Container(
        settings,
        store,
        assets,
        jobs,
        LibraryWorkflows(store, assets, jobs, indexing),
        search,
        indexing,
        annotations,
        evaluation,
        evaluation_workflows,
        retrieval_plans,
        sealed_access,
        sealed_execution,
        sealed_workflow,
        taggers,
        tags,
        tagging,
        tag_governance,
        tag_projection,
        collections,
        albums,
        hybrid,
        TagReview(store, assets, taggers, tags, tag_governance),
        source_sets,
        scopes,
        scoped_ingest,
        ingest_tagging,
        selections,
        organization_batches,
        manual_albums,
        manual_batches,
        RenditionPreparation(store, assets, jobs, selections),
    )


def image_files(settings: Settings, store=None):
    from pvi_core.assets.adapters.digikam_settings import DigiKamSettings
    return LocalImageFiles(
        settings.data_dir, settings.images, settings.display_cache.max_bytes, settings.image_stages,
        digikam_settings=DigiKamSettings(store, settings.digikam) if store is not None else None,
    )


def maintenance():
    from pvi_core.platform.adapters import maintenance as operations

    return operations


def tag_maintenance(settings: Settings):
    """Maintenance registration does not load evaluation templates or sealed sources."""
    store = Database(settings.data_dir)
    store.check_schema()
    return (
        TaggerRegistry(store, TagVisionRecords(), settings.data_dir),
        TagTaxonomy(store, TagTaxonomyRecords(), settings.modules.taxonomy),
    )


def maintenance_store(settings: Settings):
    """Open only the database; backup/migration must work before runtime startup."""
    store = Database(settings.data_dir)
    store.check_schema(allow_old=True)
    return store
