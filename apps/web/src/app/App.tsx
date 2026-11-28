import { RuntimeStatusPanel } from "../features/jobs/RuntimeStatusPanel";
import { BatchCorrectionsPage } from "../features/tags/BatchCorrectionsPage";
import type { Query } from "../features/library/BrowsePage";
import { qualifiedMediaCache } from "../shared/qualifiedMediaCache";
import { RenditionImage } from "../features/library/RenditionImage";
import {
  ThumbnailSizeControl,
  useThumbnailSize,
} from "../features/library/ThumbnailSizeControl";
import type { NavigationOrigin } from "../features/library/useBrowseNavigation";
import { ManualAlbumsPage } from "../features/collections/ManualAlbumsPage";
import { pendingManual } from "../features/collections/manualRecovery";
import { OrganizationBatchesPage } from "../features/organization/OrganizationBatchesPage";
import { pendingOrganizationBatch } from "../features/organization/batchRecovery";
import { AlbumsPage } from "../features/collections/AlbumsPage";
import { BrowsePage } from "../features/library/BrowsePage";
import {
  GalleryTagSearch,
  GalleryTagBadges,
  emptyGalleryTagDraft,
  type GalleryConcept,
  type GalleryTagEvidence,
  type GalleryTagApplication,
} from "../features/library/GalleryTagSearch";
import {
  GalleryAliases,
  pendingGalleryAlias,
} from "../features/library/GalleryAliases";
import { pendingOrganizationAsset } from "../features/library/OrganizationPanel";
import { pendingFixedSelection } from "../features/library/useFixedSelection";
import { ImportPage } from "../features/imports/ImportPage";
import { ConditionEditor } from "../shared/ConditionEditor";
import {
  allSources,
  queryFields,
  SourceScope,
  useSourceState,
} from "../shared/SourceScope";
import { TagReviewPage } from "../features/tags/TagReviewPage";
import { TagWorkbench } from "../features/tags/TagWorkbench";
import { SourceManagement } from "../features/tags/SourceManagement";
import { TaggingPanel } from "../features/tags/TaggingPanel";
import { AnnotationPage } from "../features/annotation/AnnotationPage";
import { SealedPlansPage } from "../features/annotation/SealedPlansPage";
import { SearchPage } from "../features/search/SearchPage";
import { AssetDetail } from "../features/library/AssetDetail";
import { PublishedTagComparison } from "../features/library/PublishedTagComparison";
import {
  tagExpression,
  type TagCondition,
} from "../features/library/tagPreviewQuery";
import { JobHistory } from "../features/jobs/JobHistory";
import { LibraryScope } from "../shared/LibraryScope";
import React, { useEffect, useRef, useState, useCallback } from "react";
import {
  Images,
  Search,
  ListChecks,
  Settings,
  Sun,
  Moon,
  Plus,
  ScanLine,
  RefreshCw,
  X,
  FolderOpen,
  Info,
} from "lucide-react";
import {
  APIError,
  Asset,
  Detail,
  Job,
  Library,
  mutate,
  request,
  resolvePending,
  sessionFromURL,
  setToken,
  getSessionRevision,
} from "../shared/api";
import { PrivateImage } from "../shared/PrivateImage";

type GalleryAsset = Asset & {
  matched_evidence?: GalleryTagEvidence[];
};

type GallerySearchIssue =
  | { kind: "failed" | "unknown" | "changed" }
  | { kind: "ambiguous"; candidates: GalleryConcept[] };

export default function App() {
  const [session, setSession] = useState(() => sessionFromURL());
  const [sessionInput, setSessionInput] = useState("");
  useEffect(() => {
    const reconnect = () => {
      const incoming = sessionFromURL();
      if (incoming) {
        setToken(incoming);
        setSession(incoming);
      }
    };
    window.addEventListener("hashchange", reconnect);
    return () => window.removeEventListener("hashchange", reconnect);
  }, []);
  const [page, setPageRaw] = useState("library");
  const [albumWorkspaceRoute, setAlbumWorkspaceRoute] = useState<string | null>(
    null,
  );
  useEffect(() => {
    if (page.startsWith("albums")) setAlbumWorkspaceRoute(page);
  }, [page]);
  const [theme, setTheme] = useState(
    () => localStorage.getItem("pvi.theme") || "dark",
  );
  const [libraries, setLibraries] = useState<Library[]>([]);
  const [assets, setAssets] = useState<GalleryAsset[]>([]);
  const [jobs, setJobs] = useState<Job[]>([]);
  const [scope, setScope] = useState<string[]>([]);
  const [sort, setSort] = useState("imported_desc");
  const [cursor, setCursor] = useState<string | null>(null);
  const [layered, setLayered] = useState(false);
  const [thumbnailSize, setThumbnailSize] = useThumbnailSize();
  const mediaStamp = useRef<string | null>(null);
  const [continuous, setContinuous] = useState(false);
  const [navigationOrigin, setNavigationOrigin] = useState<
    NavigationOrigin | undefined
  >();
  const [detail, setDetail] = useState<Detail | null>(null);
  const currentDetailRef = useRef(detail);
  currentDetailRef.current = detail;
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  busyRef.current = busy;
  const [loading, setLoading] = useState(false);
  const [register, setRegister] = useState(false);
  const [scan, setScan] = useState(false);
  const [path, setPath] = useState("");
  const [name, setName] = useState("");
  const [scanId, setScanId] = useState("");
  const [worker, setWorker] = useState(false);
  const [visionConfigured, setVisionConfigured] = useState(false);
  const [taxonomyConfigured, setTaxonomyConfigured] = useState(false);
  const [collectionsConfigured, setCollectionsConfigured] = useState(false);
  const [initializationSupported, setInitializationSupported] = useState(false);
  const [scopeConfigured, setScopeConfigured] = useState(false);
  const [browseConfigured, setBrowseConfigured] = useState(false);
  const [combinedConfigured, setCombinedConfigured] = useState(false);
  const [albumSeed, setAlbumSeed] = useState<
    | {
        filters: Query;
        filter_query: string;
        query_schema_version: number;
        label_scope: string;
        prediction_scope?: object | null;
      }
    | undefined
  >();
  const [fixedConfigured, setFixedConfigured] = useState(false);
  const [batchConfigured, setBatchConfigured] = useState(false);
  const [manualSupported, setManualSupported] = useState(false),
    [manualEnabled, setManualEnabled] = useState(false),
    [selectorV2, setSelectorV2] = useState(false);
  const [tagKey, setTagKey] = useState("");
  const [filterDraft, setFilterDraft] = useState("");
  const [galleryFilterOpen, setGalleryFilterOpen] = useState(false);
  const [galleryTagDraft, setGalleryTagDraft] = useState(emptyGalleryTagDraft);
  const [galleryAliasesOpen, setGalleryAliasesOpen] = useState(() =>
    Boolean(pendingGalleryAlias()),
  );
  const [filterApplied, setFilterApplied] = useState<GalleryTagApplication>({
    text: "",
    fields: queryFields("EFFECTIVE", allSources(), false),
    tag: null,
  });
  const [gallerySearchIssue, setGallerySearchIssue] =
    useState<GallerySearchIssue | null>(null);
  const [galleryConcept, setGalleryConcept] = useState<{
    id: string;
    aliasRevision?: number;
  } | null>(null);
  const [aliasRevision, setAliasRevision] = useState(0);
  const latestAliasRevision = useRef<{
    epoch: number;
    revision: number;
  } | null>(null);
  const appliedAliasRevision =
    filterApplied.tag?.mode === "name" && !filterApplied.tag.choice
      ? aliasRevision
      : 0;
  const filterRef = useRef(filterApplied);
  filterRef.current = filterApplied;
  const galleryOrigin: NavigationOrigin = filterApplied.tag
    ? {
        kind: "QUERY",
        filters: { library_ids: scope, sort },
        filter_query: filterApplied.text,
        expected_projection_id: filterApplied.tag.projectionId,
        expected_source_set_id: filterApplied.tag.sourceSetId,
        expected_tag_aliases_revision: galleryConcept?.aliasRevision,
        ...filterApplied.fields,
      }
    : { kind: "CATALOG", filters: { library_ids: scope, sort } };
  const [reference, setReference] = useState<Asset | null>(null);
  const [catalogKey, setCatalogKey] = useState("");
  const source = useSourceState(
    taxonomyConfigured && Boolean(session),
    tagKey,
    (e) => fail(e),
  );
  const [predictionDraft, setPredictionDraft] = useState(allSources);
  const [filterLabel, setFilterLabel] = useState("EFFECTIVE");
  const [selecting, setSelecting] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const listScroll = useRef(0);
  const assetFocus = useRef<string | null>(null);
  const [dense, setDense] = useState(false);
  const assetSequence = useRef(0);
  const activeRead = useRef<AbortController | null>(null);
  const navigation = useRef(0);
  const catalogRevision = useRef<number | null>(null);
  const scopeRef = useRef(scope);
  scopeRef.current = scope;
  const sortRef = useRef(sort);
  sortRef.current = sort;
  const [checkingRevision, setCheckingRevision] = useState(false);
  const annotationLeave = useRef<(() => boolean) | null>(null);
  const routeRef = useRef(page);
  routeRef.current = page;
  const annotationGuard = useCallback((fn: (() => boolean) | null) => {
    annotationLeave.current = fn;
  }, []);
  function navigateAnnotation(next: string) {
    qualifiedMediaCache.clear();
    navigation.current++;
    setDetail(null);
    setPageRaw(next);
    history.pushState(null, "", `/${next}`);
  }
  function setPage(next: string) {
    if (annotationLeave.current && !annotationLeave.current()) return;
    qualifiedMediaCache.clear();
    navigation.current++;
    setPageRaw(next);
    history.pushState(null, "", `/${next}`);
  }
  function closeDetail() {
    navigation.current++;
    if (history.state?.assetBack) history.back();
    else {
      setDetail(null);
      setPage("library");
    }
  }
  useEffect(() => {
    if (!session) return;
    setToken(session);
    function route(event?: PopStateEvent) {
      if (annotationLeave.current && !annotationLeave.current()) {
        if (event)
          (
            event as PopStateEvent & { pviGuardDenied?: boolean }
          ).pviGuardDenied = true;
        history.pushState(
          currentDetailRef.current ? { assetBack: true } : null,
          "",
          currentDetailRef.current
            ? `/assets/${currentDetailRef.current.asset_id}`
            : `/${routeRef.current}`,
        );
        return;
      }
      if (event)
        (
          event as PopStateEvent & { pviGuardChecked?: boolean }
        ).pviGuardChecked = true;
      const sequence = ++navigation.current;
      const p = location.pathname;
      if (
        p.startsWith("/assets/") &&
        !history.state?.assetBack &&
        !history.state?.browseNavigation
      )
        setNavigationOrigin(undefined);
      const asset = p.match(/^\/assets\/([^/]+)$/);
      if (asset) {
        request<Detail>(`/api/assets/${asset[1]}`)
          .then((d) => {
            if (location.pathname === p && sequence === navigation.current)
              setDetail(d);
          })
          .catch(fail);
        return;
      }
      setDetail(null);
      requestAnimationFrame(() => {
        window.scrollTo(0, listScroll.current);
        if (assetFocus.current)
          document
            .querySelector<HTMLElement>(
              `button[data-asset-id="${assetFocus.current}"]`,
            )
            ?.focus({ preventScroll: true });
      });
      setPageRaw(
        p.startsWith("/albums") ||
          p.startsWith("/tags") ||
          p.startsWith("/review") ||
          p.startsWith("/annotations") ||
          p.startsWith("/sealed") ||
          p.startsWith("/imports") ||
          p.startsWith("/browse/selections/") ||
          p.startsWith("/organization-batches") ||
          p.startsWith("/batch-tags") ||
          p.startsWith("/manual-albums") ||
          p.startsWith("/manual-member-batches") ||
          [
            "library",
            "browse",
            "search",
            "jobs",
            "settings",
            "sources",
          ].includes(p.slice(1))
          ? p.slice(1)
          : "library",
      );
    }
    route();
    window.addEventListener("popstate", route);
    return () => window.removeEventListener("popstate", route);
  }, [session]);
  useEffect(() => {
    if (!register && !scan) return;
    const previous = document.activeElement as HTMLElement | null;
    const dialog = document.querySelector<HTMLElement>('[role="dialog"]');
    const focusable = () =>
      Array.from(
        dialog?.querySelectorAll<HTMLElement>(
          "input:not([disabled]),select:not([disabled]),button:not([disabled])",
        ) || [],
      );
    focusable()[0]?.focus();
    function keys(e: KeyboardEvent) {
      if (e.key === "Escape" && !busyRef.current) {
        e.preventDefault();
        setRegister(false);
        setScan(false);
      }
      if (e.key === "Tab") {
        const nodes = focusable();
        const first = nodes[0],
          last = nodes[nodes.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last?.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first?.focus();
        }
      }
    }
    document.addEventListener("keydown", keys);
    return () => {
      document.removeEventListener("keydown", keys);
      previous?.focus();
    };
  }, [register, scan]);
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    localStorage.setItem("pvi.theme", theme);
  }, [theme]);
  function fail(e: unknown) {
    const error = e as APIError;
    if (error.code === "STALE_SESSION") return;
    const messages: Record<string, string> = {
      LIBRARY_OVERLAP: "目录已注册或与其他图库重叠",
      INVALID_LIBRARY_ROOT: "请选择与运行数据分开的有效本地目录",
      LIBRARY_BUSY: "图库正在扫描，请等待或先取消任务",
      CURSOR_STALE: "图库已更新，请刷新列表",
      ASSET_CONTENT_CHANGED:
        "原文件内容已变化，请重新扫描；旧记录不会转移给新图",
      SESSION_REQUIRED: "会话已失效，请从启动器重新连接",
    };
    setNotice(
      `${error.code || "ERROR"} · ${messages[error.code] || error.message}`,
    );
    if (error.status === 401) {
      navigation.current++;
      assetSequence.current++;
      activeRead.current?.abort();
      catalogRevision.current = null;
      setAssets([]);
      setDetail(null);
      setLibraries([]);
      setReference(null);
      setVisionConfigured(false);
      setTaxonomyConfigured(false);
      setCollectionsConfigured(false);
      setInitializationSupported(false);
      setScopeConfigured(false);
      setBrowseConfigured(false);
      setCombinedConfigured(false);
      setAlbumSeed(undefined);
      setFixedConfigured(false);
      setFilterDraft("");
      setGalleryTagDraft(emptyGalleryTagDraft());
      setGallerySearchIssue(null);
      setGalleryConcept(null);
      setFilterApplied({
        text: "",
        fields: queryFields("EFFECTIVE", allSources(), false),
        tag: null,
      });
      setCheckingRevision(false);
      setJobs([]);
      setCursor(null);
      setPath("");
      setName("");
      setScanId("");
      setRegister(false);
      setScan(false);
      setBusy(false);
      setLoading(false);
      setScope([]);
      setSessionInput("");
      setToken("");
      setSession("");
    }
  }
  function observeAliasRevision(
    revision: number,
    epoch = getSessionRevision(),
  ) {
    const previous = latestAliasRevision.current;
    const next = Math.max(
      revision,
      previous?.epoch === epoch ? previous.revision : 0,
    );
    latestAliasRevision.current = { epoch, revision: next };
    setAliasRevision(next);
  }
  async function refresh() {
    const epoch = getSessionRevision();
    const [libs, tasks, caps, rev] = await Promise.all([
      request<{ items: Library[] }>("/api/libraries"),
      request<{ items: Job[] }>("/api/jobs"),
      request<{
        worker_online: boolean;
        vision_configured: boolean;
        features?: Record<string, { available: boolean }>;
        fixed_selection_schema_versions?: number[];
        organization_batch_schema_versions?: number[];
        manual_album_schema_versions?: number[];
        manual_member_batch_schema_versions?: number[];
      }>("/api/capabilities"),
      request<{
        catalog_revision: number;
        index_revision: number;
        taxonomy_revision?: number;
        capability_revision?: number;
        tag_aliases_revision?: number;
      }>("/api/state/revisions"),
    ]);
    if (epoch !== getSessionRevision()) return;
    const changed =
      catalogRevision.current !== null &&
      catalogRevision.current !== rev.catalog_revision;
    catalogRevision.current = rev.catalog_revision;
    const nextMediaStamp = `${rev.catalog_revision}:${rev.capability_revision}:${caps.features?.["layered_browse_v1"]?.available}`;
    if (mediaStamp.current && mediaStamp.current !== nextMediaStamp)
      qualifiedMediaCache.clear();
    mediaStamp.current = nextMediaStamp;
    setLayered(caps.features?.["layered_browse_v1"]?.available || false);
    setLibraries(libs.items);
    setJobs(tasks.items);
    setWorker(caps.worker_online);
    setScopeConfigured(
      caps.features?.["assets.scoped_ingest"]?.available || false,
    );
    setBrowseConfigured(caps.features?.["assets.browse"]?.available || false);
    setCombinedConfigured(
      caps.features?.["combined_query"]?.available || false,
    );
    setContinuous(caps.features?.["continuous_browse_v1"]?.available || false);
    setFixedConfigured(
      Boolean(
        caps.features?.["assets.fixed_selection"]?.available &&
        caps.fixed_selection_schema_versions?.includes(1),
      ),
    );
    setBatchConfigured(
      Boolean(
        caps.features?.["assets.batch_organization"]?.available &&
        caps.organization_batch_schema_versions?.includes(1),
      ),
    );
    setManualSupported(
      Boolean(
        caps.manual_album_schema_versions?.includes(1) &&
        caps.manual_member_batch_schema_versions?.includes(1),
      ),
    );
    setManualEnabled(
      Boolean(caps.features?.["collections.manual_albums"]?.available),
    );
    setSelectorV2(Boolean(caps.fixed_selection_schema_versions?.includes(2)));
    setVisionConfigured(caps.vision_configured);
    setTaxonomyConfigured(
      caps.features?.["taxonomy.predictions"]?.available || false,
    );
    setCatalogKey(`${rev.catalog_revision}:${rev.index_revision}`);
    observeAliasRevision(rev.tag_aliases_revision ?? 0, epoch);
    setTagKey(
      `${rev.catalog_revision}:${rev.taxonomy_revision ?? 0}:${rev.capability_revision ?? 0}`,
    );
    setInitializationSupported(
      Boolean(
        caps.features?.["taxonomy.confirmed_initialization.v1"]?.available,
      ),
    );
    setCollectionsConfigured(
      caps.features?.["collections"]?.available || false,
    );
    if (changed) {
      navigation.current++;
      assetSequence.current++;
      activeRead.current?.abort();
      setAssets([]);
      setDetail(null);
      setCursor(null);
      setReference(null);
      const nextScope = scopeRef.current;
      // Keep an explicit selected scope; never broaden it after a library is disabled.
      await loadAssets(null, nextScope);
    }
    setCheckingRevision(false);
  }
  async function loadAssets(
    next: string | null = null,
    overrideScope?: string[],
  ) {
    const sequence = ++assetSequence.current;
    activeRead.current?.abort();
    const controller = new AbortController();
    activeRead.current = controller;
    const epoch = getSessionRevision();
    const { text, fields, tag } = filterRef.current;
    setLoading(true);
    setGallerySearchIssue(null);
    try {
      const params = new URLSearchParams({
        sort: sortRef.current,
        limit: "50",
      });
      const selectedScope = overrideScope ?? scopeRef.current;
      selectedScope.forEach((id) => params.append("library_ids", id));
      if (text.trim()) {
        params.set("filter_query", text);
        params.set("query_schema_version", String(fields.query_schema_version));
        params.set("label_scope", fields.label_scope);
        if (fields.prediction_scope)
          params.set(
            "prediction_scope",
            JSON.stringify(fields.prediction_scope),
          );
      }
      if (next) params.set("cursor", next);
      const result = await request<{
        items: GalleryAsset[];
        next_cursor: string | null;
        projection_version?: string;
        source_set_id?: string;
        resolved_refs?: string[];
        tag_aliases_revision?: number;
      }>(`/api/assets?${params}`, { signal: controller.signal });
      if (sequence !== assetSequence.current) return;
      if (
        tag &&
        (result.projection_version !== tag.projectionId ||
          result.source_set_id !== tag.sourceSetId)
      ) {
        source.refresh();
        throw new APIError(
          "SOURCE_CONTEXT_CHANGED",
          "已发布标签已更新，请重新搜图",
          409,
        );
      }
      if (tag?.mode === "name") {
        const id = result.resolved_refs?.[0];
        if (!id || (tag.choice && tag.choice.concept_id !== id)) {
          throw new APIError(
            "GALLERY_TAG_IDENTITY_INVALID",
            "无法确认规范标签身份，请重新搜图",
            409,
          );
        }
        const aliasRevision = result.tag_aliases_revision;
        const latest = latestAliasRevision.current;
        if (
          !tag.choice &&
          (aliasRevision === undefined ||
            (latest?.epoch === epoch && aliasRevision < latest.revision))
        ) {
          throw new APIError(
            "QUERY_CONTEXT_CHANGED",
            "标签别名已更新，请重新搜图",
            409,
          );
        }
        setGalleryConcept({ id, aliasRevision });
      }
      setAssets((old) =>
        next
          ? [
              ...old,
              ...result.items.filter(
                (item) => !old.some((a) => a.asset_id === item.asset_id),
              ),
            ]
          : result.items,
      );
      setCursor(result.next_cursor);
    } catch (e) {
      if (sequence !== assetSequence.current) return;
      setAssets([]);
      setCursor(null);
      setGalleryConcept(null);
      if (
        tag?.mode === "name" &&
        e instanceof APIError &&
        e.code === "QUERY_CONTEXT_CHANGED"
      ) {
        setGallerySearchIssue({ kind: "changed" });
      } else if (
        tag?.mode === "name" &&
        e instanceof APIError &&
        e.code === "UNKNOWN_CONCEPT"
      ) {
        setGallerySearchIssue({ kind: "unknown" });
      } else if (
        tag?.mode === "name" &&
        e instanceof APIError &&
        e.code === "AMBIGUOUS_ALIAS"
      ) {
        try {
          const params = new URLSearchParams({
            alias: tag.label.trim().normalize("NFC"),
          });
          const resolved = await request<{
            status: string;
            revision: number;
            matches: { concept: GalleryConcept }[];
          }>(`/api/tags/resolve-name?${params}`, { signal: controller.signal });
          if (sequence !== assetSequence.current) return;
          const latest = latestAliasRevision.current;
          if (latest?.epoch === epoch && resolved.revision < latest.revision) {
            setGallerySearchIssue({ kind: "changed" });
            return;
          }
          const candidates = [
            ...new Map(
              resolved.matches.map(({ concept }) => [
                concept.concept_id,
                concept,
              ]),
            ).values(),
          ];
          setGallerySearchIssue(
            resolved.status === "AMBIGUOUS" && candidates.length > 1
              ? { kind: "ambiguous", candidates }
              : { kind: "changed" },
          );
        } catch (lookupError) {
          if (sequence !== assetSequence.current) return;
          setGallerySearchIssue({ kind: "failed" });
          fail(lookupError);
        }
      } else {
        if (tag) setGallerySearchIssue({ kind: "failed" });
        fail(e);
      }
    } finally {
      if (sequence === assetSequence.current) setLoading(false);
    }
  }
  useEffect(() => {
    if (!session) return;
    setToken(session);
    refresh().catch(fail);
  }, [session]);
  useEffect(() => {
    if (!session) return;
    if (filterApplied.text) {
      setAssets([]);
      setCursor(null);
      setSelected(new Set());
    }
    void loadAssets();
  }, [session, scope, sort, filterApplied, tagKey, appliedAliasRevision]);
  function applyGalleryFilter(query: GalleryTagApplication) {
    assetSequence.current++;
    activeRead.current?.abort();
    setAssets([]);
    setCursor(null);
    setLoading(true);
    setGallerySearchIssue(null);
    setGalleryConcept(null);
    setSelected(new Set());
    setNotice("");
    setFilterApplied(query);
  }
  function searchFromDetail(tag: TagCondition, replace: boolean) {
    const atom = tagExpression([{ ...tag, group: "include" }], "AND");
    const keep = !replace && filterApplied.text.trim();
    const text = keep ? `(${filterApplied.text}) AND ${atom}` : atom;
    const fields = keep
      ? filterApplied.fields
      : queryFields("EFFECTIVE", allSources(), true);
    setFilterDraft(text);
    setFilterLabel(fields.label_scope);
    setPredictionDraft(fields.prediction_scope ?? allSources());
    setGalleryFilterOpen(true);
    setGalleryTagDraft(emptyGalleryTagDraft());
    applyGalleryFilter({ text, fields, tag: null });
    closeDetail();
  }
  useEffect(() => {
    if (!session) return;
    const timer = setInterval(() => {
      refresh().catch(fail);
    }, 3000);
    return () => clearInterval(timer);
  }, [session]);
  useEffect(() => {
    if (!session) return;
    const recheck = () => {
      setCheckingRevision(true);
      refresh().catch(fail);
    };
    const visibility = () => {
      if (document.hidden) setCheckingRevision(true);
      else recheck();
    };
    window.addEventListener("focus", recheck);
    document.addEventListener("visibilitychange", visibility);
    return () => {
      window.removeEventListener("focus", recheck);
      document.removeEventListener("visibilitychange", visibility);
    };
  }, [session]);
  useEffect(() => {
    if (session && jobs.some((j) => ["SUCCEEDED", "PARTIAL"].includes(j.state)))
      loadAssets();
  }, [jobs.map((j) => `${j.job_id}:${j.state}`).join("|")]);
  useEffect(() => {
    setSelected(new Set());
    setSelecting(false);
  }, [session, scope, sort, catalogKey]);
  async function action(fn: () => Promise<unknown>) {
    const epoch = getSessionRevision();
    setBusy(true);
    setNotice("");
    try {
      await fn();
      if (epoch !== getSessionRevision()) return;
      await refresh();
      await loadAssets();
    } catch (e) {
      fail(e);
    } finally {
      if (epoch === getSessionRevision()) setBusy(false);
    }
  }
  async function openAsset(asset: Asset, origin?: NavigationOrigin) {
    setNavigationOrigin(
      origin ||
        (page === "library" && (filterApplied.tag || !filterApplied.text)
          ? galleryOrigin
          : undefined),
    );
    assetFocus.current = asset.asset_id;
    listScroll.current = window.scrollY;
    const sequence = ++navigation.current;
    try {
      const result = await request<Detail>(`/api/assets/${asset.asset_id}`);
      if (sequence !== navigation.current) return;
      setDetail(result);
      history.pushState({ assetBack: true }, "", `/assets/${asset.asset_id}`);
    } catch (e) {
      if (sequence === navigation.current) fail(e);
    }
  }
  if (!session)
    return (
      <main className="connect">
        <div className="brand">PVI</div>
        <h1>连接本地工作台</h1>
        <p>
          从启动器取得本地会话链接，在当前页面打开，或粘贴到下方。会话凭据只保留在内存。
        </p>
        <input
          type="password"
          aria-label="本地会话链接"
          value={sessionInput}
          onChange={(e) => setSessionInput(e.target.value)}
          placeholder="http://127.0.0.1:8765/#token=…"
        />
        <button
          className="primary"
          onClick={() => {
            try {
              const u = new URL(sessionInput);
              if (u.hostname !== "127.0.0.1") throw Error();
              const t = new URLSearchParams(u.hash.slice(1)).get("token");
              if (!t) throw Error();
              setToken(t);
              setSession(t);
              setSessionInput("");
            } catch {
              setNotice("请输入启动器提供的有效本机链接");
            }
          }}
        >
          连接
        </button>
        <p role="alert">{notice}</p>
      </main>
    );
  return (
    <div className="shell">
      <aside>
        <div className="brand">PVI</div>
        <small>本地视觉工作台</small>
        <nav>
          <button
            className={page === "library" ? "active" : ""}
            onClick={() => {
              setPage("library");
              setDetail(null);
            }}
          >
            <Images />
            图库
          </button>
          <button
            className={page === "search" ? "active" : ""}
            onClick={() => {
              setPage("search");
              setDetail(null);
            }}
          >
            <Search />
            搜索 {!visionConfigured && <span className="nav-note">待就绪</span>}
          </button>
        </nav>
        <nav>
          <button
            className={page.startsWith("annotations") ? "active" : ""}
            onClick={() => {
              setPage("annotations");
              setDetail(null);
            }}
          >
            <ListChecks />
            标注与评测
          </button>
          {collectionsConfigured && (
            <button
              className={page.startsWith("albums") ? "active" : ""}
              onClick={() => {
                setPage("albums");
                setDetail(null);
              }}
            >
              智能相册
            </button>
          )}
          {taxonomyConfigured && (
            <button
              className={page.startsWith("review") ? "active" : ""}
              onClick={() => {
                setPage("review");
                setDetail(null);
              }}
            >
              模型对比与反馈
            </button>
          )}
          {taxonomyConfigured && (
            <button
              className={page.startsWith("tags") ? "active" : ""}
              onClick={() => {
                setPage("tags");
                setDetail(null);
              }}
            >
              标签工作台
            </button>
          )}
          {combinedConfigured && (
            <button
              className={page.startsWith("batch-tags") ? "active" : ""}
              onClick={() => {
                if (!annotationLeave.current || annotationLeave.current())
                  navigateAnnotation("batch-tags");
              }}
            >
              批量标签纠错与恢复
            </button>
          )}
          {taxonomyConfigured && (
            <button
              className={page === "sources" ? "active" : ""}
              onClick={() => {
                setPage("sources");
                setDetail(null);
              }}
            >
              模型来源管理
            </button>
          )}
          <button
            className={page.startsWith("sealed") ? "active" : ""}
            onClick={() => {
              setPage("sealed");
              setDetail(null);
            }}
          >
            <ListChecks />
            封存计划
          </button>
        </nav>
        <div className="phase-note">
          M0 / M1 · 基础版
          <br />
          原图只读 · 不上传
        </div>
        <nav className="bottom">
          <button
            className={page === "jobs" ? "active" : ""}
            onClick={() => {
              setPage("jobs");
              setDetail(null);
            }}
          >
            <ListChecks />
            任务中心
          </button>
          <button
            className={page === "settings" ? "active" : ""}
            onClick={() => {
              setPage("settings");
              setDetail(null);
            }}
          >
            <Settings />
            设置
          </button>
        </nav>
      </aside>
      <main className={checkingRevision ? "content-rechecking" : ""}>
        <header>
          <h1>
            {detail
              ? detail.display_name
              : page.startsWith("manual-")
                ? "手动相册 · 固定成员"
                : page.startsWith("imports")
                  ? "导入图片"
                  : page.startsWith("batch-tags")
                    ? "批量标签纠错"
                    : page.startsWith("organization-batches")
                      ? "批量收藏与备注"
                      : page.startsWith("browse")
                        ? "浏览与整理"
                        : page.startsWith("sealed")
                          ? "封存计划"
                          : page.startsWith("review")
                            ? "模型对比与反馈"
                            : page.startsWith("annotations")
                              ? "标注与评测"
                              : {
                                  library: "图库",
                                  browse: "浏览与整理",
                                  search: "搜索",
                                  jobs: "任务中心",
                                  settings: "设置",
                                  sources: "模型来源管理",
                                }[page]}
          </h1>
          <span className="muted">
            {worker ? "工作进程在线" : "等待工作进程"}
          </span>
          <div className="header-actions">
            {browseConfigured && (
              <button onClick={() => setPage("browse")}>浏览与整理</button>
            )}
            {manualSupported && (
              <button onClick={() => setPage("manual-albums")}>
                手动相册 · 固定成员
              </button>
            )}
            {batchConfigured && (
              <button onClick={() => setPage("organization-batches")}>
                整理批次
              </button>
            )}
            {scopeConfigured && (
              <button
                onClick={() => {
                  setDetail(null);
                  setPage("imports");
                }}
              >
                导入图片
              </button>
            )}
            {scopeConfigured && page === "jobs" && (
              <button onClick={() => setPage("imports/history")}>
                导入批次
              </button>
            )}
            <button
              aria-label="切换深浅主题"
              onClick={() => setTheme(theme === "dark" ? "light" : "dark")}
            >
              {theme === "dark" ? <Sun /> : <Moon />}
            </button>
            <button
              onClick={() => {
                setPage("jobs");
                setDetail(null);
              }}
            >
              <ListChecks />
              任务中心
            </button>
            {page === "library" && !detail && (
              <button
                className="primary"
                disabled={!libraries.some((l) => l.enabled)}
                onClick={() => {
                  setScanId(
                    scope[0] ||
                      libraries.find((l) => l.enabled)?.library_id ||
                      "",
                  );
                  setScan(true);
                }}
              >
                <ScanLine />
                扫描图库
              </button>
            )}
          </div>
        </header>
        {albumWorkspaceRoute && ["jobs", "sources"].includes(page) && (
          <div className="toolbar" aria-label="相册返回上下文">
            <button
              onClick={() => {
                setPage(albumWorkspaceRoute);
                requestAnimationFrame(() => {
                  if (routeRef.current === albumWorkspaceRoute)
                    (
                      document.querySelector<HTMLElement>(
                        '[aria-label="人工标签索引初始化"]',
                      ) ||
                      document.querySelector<HTMLElement>(
                        '[aria-label="智能相册"]',
                      )
                    )?.focus();
                });
              }}
            >
              返回相册草稿
            </button>
            <span>仅保留本会话草稿；刷新不保存名称或查询正文。</span>
          </div>
        )}
        {notice && (
          <div className="notice" role="alert">
            {notice}
            <button onClick={() => setNotice("")} aria-label="关闭提示">
              <X size={16} />
            </button>
          </div>
        )}
        {sessionStorage.getItem("pvi.pending") &&
          !(
            page.startsWith("imports") &&
            sessionStorage.getItem("pvi.import.pending")
          ) &&
          !(page.startsWith("manual-") && pendingManual()) &&
          !(
            page.startsWith("organization-batches") &&
            pendingOrganizationBatch()
          ) &&
          !(
            page.startsWith("browse") &&
            (pendingOrganizationAsset() || pendingFixedSelection())
          ) &&
          !(
            page === "library" &&
            !detail &&
            taxonomyConfigured &&
            galleryAliasesOpen &&
            pendingGalleryAlias()
          ) && (
            <div className="notice">
              上一次修改结果待确认。
              <button
                onClick={() =>
                  pendingGalleryAlias()
                    ? (setPage("library"),
                      setDetail(null),
                      setGalleryAliasesOpen(true),
                      !taxonomyConfigured &&
                        setNotice("请连接启用了标签的原图库，再查证别名操作。"))
                    : pendingManual()
                      ? setPage("manual-albums")
                      : pendingOrganizationBatch()
                        ? setPage("organization-batches")
                        : pendingOrganizationAsset() || pendingFixedSelection()
                          ? setPage("browse")
                          : resolvePending()
                              .then((r) => {
                                setNotice(
                                  r.state === "FOUND"
                                    ? "已查证：操作已提交"
                                    : "尚未查到提交回执，请勿重复以新请求提交",
                                );
                                refresh().catch(fail);
                              })
                              .catch(fail)
                }
              >
                查证结果
              </button>
            </div>
          )}
        {detail ? (
          <AssetDetail
            detail={detail}
            tagPanel={
              page === "library" && taxonomyConfigured && !detail.hidden ? (
                <PublishedTagComparison
                  assetId={detail.asset_id}
                  projectionId={
                    source.modern && source.state?.valid
                      ? source.state.projection_id
                      : undefined
                  }
                  sourceSetId={source.state?.active_source_set_id}
                  name={(id) => source.names[id] ?? id}
                  onAdd={(tag) => searchFromDetail(tag, false)}
                  onSearch={(tag) => searchFromDetail(tag, true)}
                />
              ) : undefined
            }
            continuous={continuous}
            layered={layered}
            navigationOrigin={navigationOrigin}
            onCurrent={setDetail}
            onClose={closeDetail}
            onNotice={setNotice}
            onError={fail}
            backLabel={
              page.startsWith("imports")
                ? "返回导入批次"
                : page === "search"
                  ? "返回搜索结果"
                  : "返回图库"
            }
            onManualAlbum={
              manualSupported && manualEnabled && !detail.hidden
                ? () => {
                    const id = detail.asset_id;
                    setDetail(null);
                    setPage(`manual-albums/asset/${id}`);
                  }
                : undefined
            }
            onTags={
              taxonomyConfigured
                ? () => {
                    const id = detail.asset_id;
                    setDetail(null);
                    setPage(`review/${id}`);
                  }
                : undefined
            }
            onSimilar={
              visionConfigured
                ? () => {
                    setReference(detail);
                    setDetail(null);
                    setPage("search");
                  }
                : undefined
            }
          />
        ) : page.startsWith("manual-") ? (
          <ManualAlbumsPage
            continuous={continuous}
            layered={layered}
            route={page}
            supported={manualSupported}
            enabled={manualEnabled}
            selectorV2={selectorV2}
            dataKey={`${catalogKey}:${tagKey}`}
            navigate={navigateAnnotation}
            guard={annotationGuard}
            onError={fail}
          />
        ) : page.startsWith("batch-tags") ? (
          <BatchCorrectionsPage
            selectionId={page.split("/")[1] || null}
            onNavigate={navigateAnnotation}
            onError={fail}
            guard={annotationGuard}
          />
        ) : page.startsWith("organization-batches") ? (
          <OrganizationBatchesPage
            batchId={
              page.split("/")[1] && page.split("/")[1] !== "new"
                ? page.split("/")[1]
                : null
            }
            selectionId={
              page.split("/")[1] === "new" ? page.split("/")[2] || null : null
            }
            enabled={batchConfigured}
            navigate={navigateAnnotation}
            guard={annotationGuard}
            onError={fail}
          />
        ) : page.startsWith("browse") ? (
          browseConfigured ? (
            <BrowsePage
              combined={combinedConfigured}
              taxonomy={taxonomyConfigured}
              catalogKey={tagKey}
              collections={collectionsConfigured}
              onSaveQuery={(query) => {
                setAlbumSeed({ ...query });
                navigateAnnotation("albums");
              }}
              continuous={continuous}
              layered={layered}
              libraries={libraries}
              onError={fail}
              guard={annotationGuard}
              fixedEnabled={fixedConfigured}
              batchEnabled={batchConfigured}
              manualEnabled={manualSupported && manualEnabled}
              selectionId={
                page.startsWith("browse/selections/")
                  ? page.split("/")[2]
                  : null
              }
              navigate={navigateAnnotation}
            />
          ) : (
            <p>当前服务尚未开放浏览与整理，请使用与数据版本匹配的服务。</p>
          )
        ) : page === "library" ? (
          <section>
            <div className="toolbar">
              <LibraryScope
                libraries={libraries}
                value={scope}
                onApply={(next) => {
                  qualifiedMediaCache.clear();
                  setScope(next);
                }}
                label="图库范围"
              />
              <button onClick={() => setRegister(true)}>
                <Plus />
                添加图库
              </button>
              <div className="spacer" />
              <select
                aria-label="导入时间排序"
                value={sort}
                onChange={(e) => setSort(e.target.value)}
              >
                <option value="imported_desc">导入时间：最新优先</option>
                <option value="imported_asc">导入时间：最早优先</option>
              </select>
              <button onClick={() => setDense(!dense)}>
                密度：{dense ? "紧凑" : "默认"}
              </button>
              <button aria-label="刷新图库" onClick={() => loadAssets()}>
                <RefreshCw />
              </button>
            </div>
            {taxonomyConfigured && (
              <GalleryTagSearch
                source={source}
                applied={filterApplied.tag}
                draft={galleryTagDraft}
                onDraft={setGalleryTagDraft}
                apply={applyGalleryFilter}
              />
            )}
            {taxonomyConfigured &&
              (galleryAliasesOpen ? (
                <GalleryAliases
                  key={session}
                  initialName={
                    filterApplied.tag?.label ?? galleryTagDraft.input
                  }
                  onClose={() => setGalleryAliasesOpen(false)}
                  onSaved={observeAliasRevision}
                  onError={fail}
                />
              ) : (
                <button onClick={() => setGalleryAliasesOpen(true)}>
                  管理别名
                </button>
              ))}
            {taxonomyConfigured && (
              <details
                open={galleryFilterOpen}
                onToggle={(event) =>
                  setGalleryFilterOpen(event.currentTarget.open)
                }
              >
                <summary>标签筛选</summary>
                <label>
                  图库标签范围
                  <select
                    value={filterLabel}
                    onChange={(e) => setFilterLabel(e.target.value)}
                  >
                    <option value="EFFECTIVE">有效标签（含预测）</option>
                    <option value="CONFIRMED">仅已确认</option>
                    {source.modern && (
                      <option value="PREDICTED">仅模型判断</option>
                    )}
                  </select>
                </label>
                <SourceScope
                  value={predictionDraft}
                  onChange={setPredictionDraft}
                  labelScope={filterLabel}
                  onLabelScope={setFilterLabel}
                  source={source}
                  disabled={loading}
                />
                <ConditionEditor
                  scope={filterLabel}
                  predictionScope={predictionDraft}
                  modern={source.modern}
                  label="图库筛选条件"
                  value={filterDraft}
                  onChange={setFilterDraft}
                  libraryIds={scope}
                  onError={fail}
                />
                <button
                  disabled={loading}
                  onClick={() =>
                    applyGalleryFilter({
                      text: filterDraft,
                      fields: queryFields(
                        filterLabel,
                        predictionDraft,
                        source.modern,
                      ),
                      tag: null,
                    })
                  }
                >
                  应用图库筛选
                </button>
                <p>
                  当前已应用：
                  {filterApplied.tag?.label ||
                    filterApplied.text ||
                    "无标签限制"}
                  ；编辑草稿后需应用。
                </p>
              </details>
            )}
            <div className="summary">
              <span>已显示 {assets.length} 张</span>
              {filterApplied.tag && (
                <span className="gallery-tag-summary">
                  {filterApplied.tag.label} · {filterApplied.tag.rangeLabel}
                  {filterApplied.tag.choice &&
                    ` · ${filterApplied.tag.choice.display_name}`}
                </span>
              )}
              <span>
                {visionConfigured
                  ? "本地实验编码器已配置"
                  : "扫描与浏览已可用 · 语义检索尚未启用"}
              </span>
            </div>
            <div className="toolbar">
              <button
                onClick={() => {
                  setSelecting(!selecting);
                  setSelected(new Set());
                }}
              >
                {selecting ? "取消选择" : "选择"}
              </button>
              {selecting && (
                <>
                  <span role="status">已选 {selected.size} 张</span>
                  <button
                    onClick={() =>
                      setSelected(new Set(assets.map((a) => a.asset_id)))
                    }
                  >
                    全选已加载 {assets.length} 张
                  </button>
                  <button onClick={() => setSelected(new Set())}>
                    清空选择
                  </button>
                  <span className="muted">
                    批量标签和隐藏操作将在 M2 启用。
                  </span>
                </>
              )}
            </div>
            {loading && assets.length === 0 ? (
              <div className="empty">正在读取图库…</div>
            ) : gallerySearchIssue?.kind === "ambiguous" &&
              filterApplied.tag ? (
              <div className="panel" aria-label="选择标签概念">
                <p role="status">
                  「{filterApplied.tag.label}」对应多个标签，请选择一个。
                </p>
                <div className="toolbar gallery-tag-search">
                  {gallerySearchIssue.candidates.map((choice) => (
                    <button
                      key={choice.concept_id}
                      onClick={() => {
                        const tag = filterApplied.tag!;
                        setGalleryTagDraft({
                          ...galleryTagDraft,
                          input: tag.label,
                          searchMode: "name",
                        });
                        applyGalleryFilter({
                          ...filterApplied,
                          text: `canonical:${JSON.stringify(choice.slug)}`,
                          tag: { ...tag, choice },
                        });
                      }}
                    >
                      {choice.display_name} ({choice.slug})
                    </button>
                  ))}
                </div>
              </div>
            ) : assets.length === 0 && filterApplied.tag ? (
              <div className="empty" role="status">
                {gallerySearchIssue?.kind === "unknown"
                  ? `「${filterApplied.tag.label}」没有已登记的标签名或别名。`
                  : gallerySearchIssue?.kind === "changed"
                    ? "词表已更新，请重新搜图。"
                    : gallerySearchIssue
                      ? "标签搜索失败，请重新搜图。"
                      : `没有匹配标签 ${filterApplied.tag.label} 的图片。`}
              </div>
            ) : assets.length === 0 ? (
              <div className="empty">
                <FolderOpen size={48} />
                <h2>
                  {libraries.length
                    ? "还没有可浏览的图片"
                    : "添加你的第一个图库"}
                </h2>
                <p>
                  只建立本地索引，不修改原文件。支持静态 JPEG、PNG 和 WebP。
                </p>
                <button className="primary" onClick={() => setRegister(true)}>
                  <Plus />
                  添加图库
                </button>
              </div>
            ) : (
              <>
                {layered && (
                  <ThumbnailSizeControl
                    value={thumbnailSize}
                    onChange={setThumbnailSize}
                  />
                )}
                <div
                  className={`gallery ${dense ? "dense" : ""}`}
                  style={
                    layered
                      ? {
                          gridTemplateColumns: `repeat(auto-fill,minmax(min(100%,${thumbnailSize}px),1fr))`,
                        }
                      : undefined
                  }
                >
                  {assets.map((a) => (
                    <div className="selectable-asset" key={a.asset_id}>
                      {selecting && (
                        <label className="selection-check">
                          <input
                            type="checkbox"
                            aria-label={`选择 ${a.display_name}`}
                            checked={selected.has(a.asset_id)}
                            onChange={(e) =>
                              setSelected((old) => {
                                const next = new Set(old);
                                if (e.target.checked) next.add(a.asset_id);
                                else next.delete(a.asset_id);
                                return next;
                              })
                            }
                          />
                          选择此图
                        </label>
                      )}
                      <button
                        className="asset"
                        data-asset-id={a.asset_id}
                        onClick={() => openAsset(a)}
                      >
                        <div
                          className="thumb"
                          style={
                            layered ? { height: thumbnailSize } : undefined
                          }
                        >
                          {layered ? (
                            <RenditionImage
                              assetId={a.asset_id}
                              alt={a.display_name}
                              size={thumbnailSize}
                              origin={galleryOrigin}
                              dataKey={catalogKey}
                            />
                          ) : (
                            <PrivateImage
                              assetId={a.asset_id}
                              alt={a.display_name}
                            />
                          )}
                        </div>
                        <div className="asset-caption">
                          <span title={a.display_name}>{a.display_name}</span>
                          <small>
                            {a.width} × {a.height}
                          </small>
                          {filterApplied.tag && (
                            <GalleryTagBadges
                              tag={filterApplied.tag}
                              evidence={a.matched_evidence}
                              conceptId={galleryConcept?.id}
                            />
                          )}
                        </div>
                      </button>
                    </div>
                  ))}
                </div>
                {cursor && (
                  <div className="more">
                    <button
                      disabled={loading}
                      onClick={() => loadAssets(cursor)}
                    >
                      {loading ? "加载中…" : "加载更多"}
                    </button>
                  </div>
                )}
              </>
            )}
          </section>
        ) : page.startsWith("sealed") ? (
          <SealedPlansPage
            key={page}
            planId={page.split("/")[1] || null}
            navigate={navigateAnnotation}
            onError={fail}
            guard={annotationGuard}
            catalogKey={catalogKey}
          />
        ) : page.startsWith("annotations") ? (
          <AnnotationPage
            projectId={page.split("/")[1] || null}
            libraries={libraries}
            navigate={navigateAnnotation}
            onError={fail}
            guard={annotationGuard}
            catalogKey={catalogKey}
          />
        ) : page.startsWith("imports") ? null : page.startsWith(
            "albums",
          ) ? null : page.startsWith("review") ? (
          <TagReviewPage
            assetId={page.split("/")[1]}
            onError={fail}
            guard={annotationGuard}
          />
        ) : page === "sources" ? (
          <SourceManagement
            libraries={libraries}
            onError={fail}
            guard={annotationGuard}
          />
        ) : page.startsWith("tags") ? (
          <TagWorkbench
            libraries={libraries}
            catalogKey={catalogKey}
            assetId={page.split("/")[1]}
            onError={fail}
            guard={annotationGuard}
          />
        ) : page === "search" ? null : page === "jobs" ? (
          <JobHistory
            onError={fail}
            busy={busy}
            onCancel={(id) => action(() => mutate(`/api/jobs/${id}/cancel`))}
            onRetry={(id) => action(() => mutate(`/api/jobs/${id}/retry`))}
          />
        ) : (
          <section>
            <RuntimeStatusPanel onError={fail} onJobs={() => setPage("jobs")} />
            <div className="panel">
              <h2>图库管理</h2>
              <button onClick={() => setRegister(true)}>
                <Plus />
                添加图库
              </button>
              {libraries.map((l) => (
                <div className="library-row" key={l.library_id}>
                  <div>
                    <strong>{l.display_name}</strong>
                    <p>{l.root}</p>
                  </div>
                  <button
                    disabled={busy}
                    onClick={() => {
                      if (
                        l.enabled &&
                        !confirm("停用此图库？不会删除原始文件。")
                      )
                        return;
                      action(() =>
                        mutate(
                          `/api/libraries/${l.library_id}/${l.enabled ? "disable" : "enable"}`,
                          { expected_revision: l.revision },
                        ),
                      );
                    }}
                  >
                    {l.enabled ? "停用" : "重新启用"}
                  </button>
                </div>
              ))}
            </div>
            <TaggingPanel
              catalogKey={catalogKey}
              libraries={libraries}
              onError={fail}
              guard={annotationGuard}
            />
            <div className="panel">
              <h2>界面</h2>
              <button
                onClick={() => setTheme(theme === "dark" ? "light" : "dark")}
              >
                {theme === "dark" ? "使用浅色主题" : "使用深色主题"}
              </button>
              <p>
                <Info size={16} />{" "}
                个性化与联网模块尚未开放；已支持的模块可在桌面启动配置中设置，重启后生效。
              </p>
            </div>
          </section>
        )}
        {(page.startsWith("albums") || albumWorkspaceRoute) && (
          <div hidden={!page.startsWith("albums") || !!detail}>
            <AlbumsPage
              key={session}
              id={
                (page.startsWith("albums")
                  ? page
                  : albumWorkspaceRoute || "albums"
                ).split("/")[1]
              }
              active={page.startsWith("albums")}
              layered={layered}
              combinedSupported={combinedConfigured}
              seed={albumSeed}
              initializationSupported={initializationSupported}
              libraries={libraries}
              catalogKey={tagKey}
              taxonomy={taxonomyConfigured}
              onError={fail}
              onOpen={openAsset}
              onNavigate={setPage}
              guard={annotationGuard}
            />
          </div>
        )}
        {page.startsWith("imports") && (
          <div hidden={!!detail}>
            {scopeConfigured ? (
              <ImportPage
                route={page}
                libraries={libraries}
                onNavigate={navigateAnnotation}
                onRegister={() => setRegister(true)}
                onOpen={openAsset}
                onError={fail}
                guard={annotationGuard}
              />
            ) : (
              <p>范围导入界面不可用，请刷新能力状态。</p>
            )}
          </div>
        )}
        {
          <div hidden={page !== "search" || !!detail}>
            <SearchPage
              configured={visionConfigured}
              taxonomy={taxonomyConfigured}
              libraries={libraries}
              reference={reference}
              onClearReference={() => setReference(null)}
              onOpen={openAsset}
              onJobs={() => setPage("jobs")}
              catalogKey={
                taxonomyConfigured ? `${catalogKey}:${tagKey}` : catalogKey
              }
              onError={fail}
            />
          </div>
        }
      </main>
      {register && (
        <div className="backdrop">
          <form
            className="dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="register-title"
            onSubmit={(e) => {
              e.preventDefault();
              action(async () => {
                await mutate("/api/libraries", {
                  root: path,
                  display_name: name,
                });
                setRegister(false);
                setPath("");
                setName("");
                setNotice("图库已注册，可开始扫描。");
              });
            }}
          >
            <h2 id="register-title">添加本地图库</h2>
            {notice && <p role="alert">{notice}</p>}
            <p>图片不会上传，原文件不会被修改。</p>
            <label>
              显示名称
              <input
                required
                value={name}
                onChange={(e) => setName(e.target.value)}
                disabled={busy}
                placeholder="我的插画"
              />
            </label>
            <label>
              绝对目录路径
              <input
                required
                value={path}
                onChange={(e) => setPath(e.target.value)}
                disabled={busy}
                placeholder="D:\Pictures"
              />
            </label>
            <div className="dialog-actions">
              <button
                type="button"
                disabled={busy}
                onClick={() => setRegister(false)}
              >
                取消
              </button>
              <button className="primary" disabled={busy}>
                {busy ? "注册中…" : "注册图库"}
              </button>
            </div>
          </form>
        </div>
      )}
      {scan && (
        <div className="backdrop">
          <form
            className="dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="scan-title"
            onSubmit={(e) => {
              e.preventDefault();
              action(async () => {
                await mutate("/api/libraries/scan", {
                  library_id: scanId,
                  force_verify: true,
                });
                setScan(false);
                setPage("jobs");
              });
            }}
          >
            <h2 id="scan-title">扫描图库</h2>
            {notice && <p role="alert">{notice}</p>}
            <select
              aria-label="扫描目标"
              value={scanId}
              onChange={(e) => setScanId(e.target.value)}
            >
              {libraries
                .filter((l) => l.enabled)
                .map((l) => (
                  <option key={l.library_id} value={l.library_id}>
                    {l.display_name}
                  </option>
                ))}
            </select>
            <p>
              内容哈希核验、静态图片解码和缩略图。超过 100 MiB
              的文件及不支持的格式会隔离或跳过。
            </p>
            <p className="muted">
              {visionConfigured
                ? "扫描后将构建全库实验索引，完成后在搜索页显式启用。"
                : "本次不计划视觉编码与索引。"}
            </p>
            <div className="dialog-actions">
              <button
                type="button"
                disabled={busy}
                onClick={() => setScan(false)}
              >
                取消
              </button>
              <button className="primary" disabled={busy || !scanId}>
                开始扫描
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
