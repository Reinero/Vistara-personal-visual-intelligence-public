import { BasicFilterFields } from "../library/BasicFilterFields";
import { defaults, type Query } from "../library/BrowsePage";
import { RenditionImage } from "../library/RenditionImage";
import {
  ThumbnailSizeControl,
  useThumbnailSize,
} from "../library/ThumbnailSizeControl";
import type { NavigationOrigin } from "../library/useBrowseNavigation";
import { useConfirmedInitialization } from "./useConfirmedInitialization";
import { ConfirmedInitializationCard } from "./ConfirmedInitializationCard";
import { useEffect, useRef, useState } from "react";
import {
  APIError,
  Asset,
  Library,
  mutate,
  request,
  resolvePending,
} from "../../shared/api";
import { ConditionEditor, Expression } from "../../shared/ConditionEditor";
import {
  PredictionScope,
  allSources,
  queryFields,
  SourceScope,
  useSourceState,
} from "../../shared/SourceScope";
import { LibraryScope } from "../../shared/LibraryScope";
import { PrivateImage } from "../../shared/PrivateImage";
import { Explained, ResultExplanation } from "../../shared/ResultExplanation";
type Definition = {
  version: 1 | 2 | 3;
  browse_filters?: Query;
  name: string;
  query_schema_version: number;
  label_scope: "EFFECTIVE" | "CONFIRMED" | "PREDICTED";
  prediction_scope?: PredictionScope | null;
  filter_expression: Expression;
  library_scope: { mode: "ALL_ENABLED" | "FIXED_IDS"; ids: string[] };
  include_hidden: boolean;
  sort: string;
};
type Album = {
  album_id: string;
  revision: number;
  state: string;
  name: string;
  definition: Definition;
  reason_code?: string | null;
  scope_upgrade_suggestion?: {
    source_id: string | null;
    prediction_scope: PredictionScope | null;
  };
};
type Items = {
  items: (Asset & Explained)[];
  next_cursor: string | null;
  count: number;
  unknown_count: number;
  scope_status: string;
  projection_version?: string | null;
  album_revision: number;
};
const BOX = "pvi.albums.pending";
export function AlbumsPage({
  id,
  libraries,
  catalogKey,
  taxonomy,
  onError,
  onOpen,
  onNavigate,
  guard,
  active = true,
  layered = false,
  initializationSupported = false,
  combinedSupported = false,
  seed,
}: {
  active?: boolean;
  layered?: boolean;
  initializationSupported?: boolean;
  combinedSupported?: boolean;
  seed?: {
    filters: Query;
    filter_query: string;
    query_schema_version: number;
    label_scope: string;
    prediction_scope?: object | null;
  };
  id?: string;
  libraries: Library[];
  catalogKey: string;
  taxonomy: boolean;
  onError: (e: unknown) => void;
  onOpen: (a: Asset, origin?: NavigationOrigin) => void;
  onNavigate: (path: string) => void;
  guard: (fn: (() => boolean) | null) => void;
}) {
  const [combinedMode, setCombinedMode] = useState(false);
  const [seedQueryVersion, setSeedQueryVersion] = useState<number | null>(null);
  const [basic, setBasic] = useState<Query>(defaults);
  const [thumbnailSize, setThumbnailSize] = useThumbnailSize();
  const [albums, setAlbums] = useState<Album[]>([]),
    [nextList, setNextList] = useState<string | null>(null),
    [showArchived, setShowArchived] = useState(false),
    [album, setAlbum] = useState<Album | null>(null),
    [name, setName] = useState(""),
    [text, setText] = useState(""),
    [scope, setScope] = useState<string[]>([]),
    [labelScope, setLabelScope] = useState<
      "EFFECTIVE" | "CONFIRMED" | "PREDICTED"
    >("EFFECTIVE"),
    [hidden, setHidden] = useState(false),
    [sort, setSort] = useState<string>("imported_desc"),
    [preview, setPreview] = useState<{
      definition: Definition;
      preview_token: string;
      count: number | null;
      unknown_count: number | null;
      count_status?: string;
    } | null>(null),
    [items, setItems] = useState<Items | null>(null),
    [message, setMessage] = useState(""),
    [busy, setBusy] = useState(false),
    [pending, setPending] = useState(() => sessionStorage.getItem(BOX));
  const source = useSourceState(taxonomy && active, catalogKey, onError);
  const [prediction, setPrediction] = useState(allSources);
  const [upgrade, setUpgrade] = useState(false);
  const modern = album
    ? album.definition.query_schema_version === 3 || upgrade
    : seedQueryVersion !== null
      ? seedQueryVersion === 3
      : source.modern;
  const epoch = useRef(0),
    alive = useRef(true),
    working = useRef(false),
    last = useRef<{ path: string; body: object } | null>(null);
  const [loading, setLoading] = useState(false);
  const [memberLoading, setMemberLoading] = useState(false);
  const readIdentity = useRef<string | undefined>(id);
  const init = useConfirmedInitialization({
    active,
    supported: initializationSupported,
    enabled: taxonomy,
    dataKey: catalogKey,
    route: id ? `albums/${id}` : "albums",
    onError,
    onIdentityChanged: () => {
      setName("");
      setText("");
      setAlbum(null);
      setItems(null);
      setPreview(null);
      setScope([]);
      setLabelScope("EFFECTIVE");
      setPrediction(allSources());
      setHidden(false);
      setSort("imported_desc");
      setDraftDirty(false);
    },
    onReady: () => {
      source.refresh();
      previewEpoch.current++;
      setPreview(null);
    },
  });
  const [draftDirty, setDraftDirty] = useState(false);
  const locked =
    busy ||
    !!pending ||
    init.locked ||
    init.foreign ||
    loading ||
    (!!(id || readIdentity.current) && !album);
  const previewEpoch = useRef(0);
  const [reentry, setReentry] = useState(false);
  const [recoveryFields, setRecoveryFields] = useState({
    directory: false,
    path: false,
  });
  const [recoveryDirectory, setRecoveryDirectory] = useState("");
  const [recoveryPath, setRecoveryPath] = useState("");
  const listEpoch = useRef(0);
  useEffect(() => {
    if (!active) return;
    guard(
      () =>
        (!working.current &&
          !sessionStorage.getItem(BOX) &&
          !init.locked &&
          !draftDirty) ||
        window.confirm(
          "有未保存相册草稿或待确认请求，是否离开？同会话返回仍保留草稿。",
        ),
    );
    return () => guard(null);
  }, [guard, active, init.locked, draftDirty]);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      epoch.current++;
      previewEpoch.current++;
    };
  }, []);
  function fail(e: unknown) {
    if (!alive.current) return;
    setMessage((e as Error).message);
    if (e instanceof APIError && [401, 403].includes(e.status)) {
      setAlbums([]);
      setAlbum(null);
      setItems(null);
      setPreview(null);
      setName("");
      setText("");
    }
    onError(e);
  }
  async function list(cursor: string | null = null) {
    if (!active) return;
    const ticket = ++listEpoch.current;
    const r = await request<{ items: Album[]; next_cursor: string | null }>(
      `/api/albums?state=${showArchived ? "ALL" : "ACTIVE"}${cursor ? "&cursor=" + encodeURIComponent(cursor) : ""}`,
    );
    if (alive.current && ticket === listEpoch.current) {
      setAlbums((old) => (cursor ? [...old, ...r.items] : r.items));
      setNextList(r.next_cursor);
    }
  }
  async function members(
    identity: string,
    cursor: string | null = null,
    revision = album?.revision,
  ) {
    const ticket = ++epoch.current;
    setMemberLoading(true);
    if (!cursor) setItems(null);
    try {
      const r = await request<Items>(
        `/api/albums/${identity}/items${cursor ? "?cursor=" + encodeURIComponent(cursor) : ""}`,
      );
      if (alive.current && ticket === epoch.current) {
        if (r.album_revision !== revision)
          throw new APIError(
            "QUERY_CONTEXT_CHANGED",
            "相册定义已在其他标签页更改，请刷新定义与版本",
            409,
          );
        setItems((old) =>
          cursor && old ? { ...r, items: [...old.items, ...r.items] } : r,
        );
      }
    } catch (e) {
      if (ticket === epoch.current) {
        setItems(null);
        fail(e);
      }
    } finally {
      if (alive.current && ticket === epoch.current) setMemberLoading(false);
    }
  }
  async function load(identity = id) {
    if (!active) return;
    setDraftDirty(false);
    const ticket = ++epoch.current;
    readIdentity.current = identity;
    setMemberLoading(false);
    setLoading(true);
    setAlbum(null);
    setItems(null);
    setPreview(null);
    previewEpoch.current++;
    try {
      if (!identity) {
        setCombinedMode(false);
        setSeedQueryVersion(null);
        setBasic(defaults());
        setAlbum(null);
        setName("");
        setText("");
        setScope([]);
        setLabelScope("EFFECTIVE");
        setHidden(false);
        setSort("imported_desc");
        return;
      }
      const a = await request<Album>(`/api/albums/${identity}`);
      if (ticket !== epoch.current || !alive.current) return;
      setAlbum(a);
      setCombinedMode(a.definition.version === 3);
      setBasic(a.definition.browse_filters || defaults());
      setUpgrade(false);
      setPrediction(a.definition.prediction_scope || allSources());
      setName(a.name);
      const draftText = editableRuleText(a.definition);
      if (a.reason_code === "QUERY_INVALID" || draftText === null) {
        setAlbum({ ...a, reason_code: "QUERY_INVALID" });
        // Invalid durable definitions are readable for controlled repair only.
        // Never render their AST or execute default/reconstructed conditions.
        setText("");
        setScope([]);
        setLabelScope("CONFIRMED");
        setHidden(false);
        setSort("imported_desc");
        setMessage(
          "已保存规则无效，成员查询已停止。请重新填写条件并确认图库范围、标签范围等设置，预览后保存修复；仍可改名或归档。",
        );
        return;
      }
      setScope(a.definition.library_scope.ids);
      setLabelScope(a.definition.label_scope);
      setHidden(a.definition.include_hidden);
      setSort(a.definition.sort);
      setText(draftText);
      setLoading(false);
      if (
        a.state === "ACTIVE" &&
        (taxonomy ||
          (a.definition.version === 3 &&
            !a.definition.filter_expression.root)) &&
        !a.reason_code
      )
        await members(a.album_id, null, a.revision);
    } catch (e) {
      if (ticket === epoch.current) fail(e);
    } finally {
      if (ticket === epoch.current && alive.current) setLoading(false);
    }
  }
  useEffect(() => {
    void list().catch(fail);
  }, [showArchived]);
  useEffect(() => {
    void load();
  }, [id]);
  useEffect(() => {
    if (!active) return;
    epoch.current++;
    previewEpoch.current++;
    setItems(null);
    setMemberLoading(false);
    setPreview(null);
    if (id && !album) void load(id);
    else if (
      album &&
      album.album_id === id &&
      (taxonomy ||
        (album.definition.version === 3 &&
          !album.definition.filter_expression.root)) &&
      album.state === "ACTIVE" &&
      !album.reason_code &&
      !working.current &&
      !pending
    ) {
      // Late initial capability/catalog hydration can invalidate the first member read.
      // Refresh saved-rule members only; never replace the user's editable draft.
      void members(album.album_id, null, album.revision);
    }
  }, [catalogKey, taxonomy, active]);
  useEffect(() => {
    previewEpoch.current++;
    setPreview(null);
  }, [
    name,
    text,
    JSON.stringify(scope),
    labelScope,
    hidden,
    sort,
    JSON.stringify(prediction),
    modern,
    combinedMode,
    JSON.stringify(basic),
  ]);
  useEffect(() => {
    if (!seed || id) return;
    setAlbum(null);
    setName("");
    setSeedQueryVersion(seed.query_schema_version);
    setCombinedMode(true);
    setBasic(seed.filters);
    setText(seed.filter_query);
    setScope(seed.filters.library_ids);
    setSort(seed.filters.sort);
    setHidden(false);
    setLabelScope(seed.label_scope as typeof labelScope);
    setPrediction((seed.prediction_scope as PredictionScope) || allSources());
    setDraftDirty(true);
    setPreview(null);
  }, [seed]);
  async function prepare() {
    if (
      working.current ||
      loading ||
      ((!combinedMode || Boolean(text.trim())) &&
        (!taxonomy || !source.ready)) ||
      init.locked ||
      init.foreign
    )
      return;
    const ticket = ++previewEpoch.current;
    setPreview(null);
    setBusy(true);
    working.current = true;
    try {
      const n =
        combinedMode && !text.trim()
          ? {
              expression: {
                ast_version: 1 as const,
                tag_source: null,
                root: null,
              },
            }
          : await request<{ expression: Expression }>("/api/query/normalize", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                text,
                ...queryFields(labelScope, prediction, modern),
              }),
            });
      const definition: Definition = {
        version: combinedMode ? 3 : modern ? 2 : 1,
        ...(combinedMode
          ? { browse_filters: { ...basic, library_ids: scope, sort } }
          : {}),
        name,
        ...queryFields(labelScope, prediction, modern),
        label_scope: labelScope,
        ...(combinedMode
          ? {
              prediction_scope:
                modern && labelScope !== "CONFIRMED" ? prediction : null,
            }
          : {}),
        ...(combinedMode && !text.trim()
          ? {
              query_schema_version: 3,
              label_scope: "CONFIRMED" as const,
              prediction_scope: null,
            }
          : {}),
        filter_expression: n.expression,
        library_scope: {
          mode: scope.length ? "FIXED_IDS" : "ALL_ENABLED",
          ids: scope,
        },
        include_hidden: combinedMode ? false : hidden,
        sort,
      };
      const p = await request<NonNullable<typeof preview>>(
        "/api/albums/preview",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ definition }),
        },
      );
      if (alive.current && ticket === previewEpoch.current) {
        setPreview(p);
        setMessage("预览已准备，保存时会重新检查版本。");
      } else if (alive.current) {
        setMessage("查询或来源上下文已变化，当前预览已失效，请重新预览。");
      }
    } catch (e) {
      fail(e);
    } finally {
      working.current = false;
      setBusy(false);
    }
  }
  async function write(path: string, body: object) {
    if (working.current) return;
    working.current = true;
    epoch.current++;
    setMemberLoading(false);
    setItems(null);
    setBusy(true);
    last.current = { path, body };
    const value = body as {
      definition?: Definition;
      preview_token?: string;
      expected_revision?: number;
      name?: string;
    };
    if (!sessionStorage.getItem("pvi.pending"))
      sessionStorage.setItem(
        BOX,
        JSON.stringify({
          path,
          kind: value.definition
            ? "rule"
            : value.name !== undefined
              ? "rename"
              : "state",
          preview_token: value.preview_token,
          expected_revision: value.expected_revision,
          directory_text: Boolean(value.definition?.browse_filters?.directory),
          path_text: Boolean(value.definition?.browse_filters?.path_text),
          settings: value.definition
            ? {
                label_scope: value.definition.label_scope,
                version: value.definition.version,
                query_schema_version: value.definition.query_schema_version,
                ...(value.definition.version >= 2
                  ? { prediction_scope: value.definition.prediction_scope }
                  : {}),
                ...(value.definition.version === 3 &&
                value.definition.browse_filters
                  ? {
                      browse_filters: {
                        ...value.definition.browse_filters,
                        directory:
                          value.definition.browse_filters.directory === null
                            ? null
                            : "",
                        path_text: "",
                      },
                    }
                  : {}),
                library_scope: value.definition.library_scope,
                include_hidden: value.definition.include_hidden,
                sort: value.definition.sort,
              }
            : null,
        }),
      );
    try {
      const a = await mutate<Album>(path, body);
      sessionStorage.removeItem(BOX);
      setPending(null);
      setReentry(false);
      setAlbum(a);
      setPreview(null);
      setItems(null);
      setDraftDirty(false);
      setMessage("修改已保存。成员是动态结果，请刷新读取。");
      await list();
    } catch (e) {
      if (sessionStorage.getItem("pvi.pending")) setPending(path);
      else {
        sessionStorage.removeItem(BOX);
        setPending(null);
      }
      fail(e);
    } finally {
      working.current = false;
      setBusy(false);
    }
  }
  async function recover() {
    setBusy(true);
    working.current = true;
    try {
      const r = await resolvePending();
      if (r.state === "FOUND" || r.state === "NONE") {
        sessionStorage.removeItem(BOX);
        setPending(null);
        setMessage("已查证修改，请刷新定义确认当前版本。");
        const found = "result" in r ? (r.result as Album) : null;
        await load(found?.album_id || id || album?.album_id);
        await list();
      } else {
        const metadata = JSON.parse(sessionStorage.getItem(BOX) || "null") as {
          settings?: Partial<Definition>;
          directory_text?: boolean;
          path_text?: boolean;
        } | null;
        if (metadata?.settings?.version === 3) {
          if (!metadata.settings.browse_filters)
            throw new APIError(
              "RECOVERY_INPUT_MISSING",
              "原组合规则恢复信息缺失，请保留原key查证",
              409,
            );
          setCombinedMode(true);
          setBasic(metadata.settings.browse_filters);
          setScope(metadata.settings.library_scope?.ids || []);
          setSort(
            metadata.settings.sort || metadata.settings.browse_filters.sort,
          );
          setHidden(false);
          setSeedQueryVersion(metadata.settings.query_schema_version || 3);
          setLabelScope(metadata.settings.label_scope || "CONFIRMED");
          setPrediction(metadata.settings.prediction_scope || allSources());
          setRecoveryFields({
            directory: Boolean(metadata.directory_text),
            path: Boolean(metadata.path_text),
          });
        }
        setReentry(true);
        setMessage(
          "尚未查到回执；保留原输入同键重试。刷新后需重新填写原输入，查询和相册名称未存入浏览器。",
        );
      }
    } catch (e) {
      fail(e);
    } finally {
      working.current = false;
      setBusy(false);
    }
  }
  async function reenter() {
    const saved = sessionStorage.getItem(BOX);
    if (!saved) return;
    const retry = JSON.parse(saved) as {
      path: string;
      kind: string;
      preview_token?: string;
      expected_revision?: number;
      settings: Pick<
        Definition,
        | "label_scope"
        | "library_scope"
        | "include_hidden"
        | "sort"
        | "version"
        | "query_schema_version"
        | "prediction_scope"
        | "browse_filters"
      >;
      directory_text?: boolean;
      path_text?: boolean;
    };
    try {
      let body: object = { expected_revision: retry.expected_revision };
      if (retry.kind === "rename") body = { ...body, name };
      if (retry.kind === "rule") {
        const n =
          retry.settings.version === 3 && !text.trim()
            ? {
                expression: {
                  ast_version: 1 as const,
                  tag_source: null,
                  root: null,
                },
              }
            : await request<{ expression: Expression }>(
                "/api/query/normalize",
                {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({
                    text,
                    query_schema_version:
                      retry.settings.query_schema_version || 2,
                    label_scope: retry.settings.label_scope,
                    ...(retry.settings.version >= 2
                      ? { prediction_scope: retry.settings.prediction_scope }
                      : {}),
                  }),
                },
              );
        body = {
          definition: {
            name,
            filter_expression: n.expression,
            ...retry.settings,
            ...(retry.settings.version === 3 && retry.settings.browse_filters
              ? {
                  browse_filters: {
                    ...retry.settings.browse_filters,
                    directory: retry.directory_text
                      ? recoveryDirectory
                      : retry.settings.browse_filters.directory,
                    path_text: retry.path_text ? recoveryPath : "",
                  },
                }
              : {}),
            version: retry.settings.version || 1,
            query_schema_version: retry.settings.query_schema_version || 2,
          },
          preview_token: retry.preview_token,
          ...(retry.expected_revision
            ? { expected_revision: retry.expected_revision }
            : {}),
        };
      }
      await write(retry.path, body);
    } catch (e) {
      fail(e);
    }
  }
  return (
    <section aria-label="智能相册" tabIndex={-1}>
      <h2>智能相册 · 动态规则</h2>
      <p>成员随新图、预测发布和纠错变化；保存相册不会移动或修改原图。</p>
      {message && <p role="status">{message}</p>}
      {pending && (
        <div role="alert">
          <p>上次修改结果尚未确认。</p>
          <button disabled={busy} onClick={() => void recover()}>
            查证相册修改
          </button>
          {reentry && recoveryFields.directory && (
            <label>
              原目录（根内相对路径）
              <input
                disabled={busy}
                value={recoveryDirectory}
                onChange={(e) => setRecoveryDirectory(e.target.value)}
              />
            </label>
          )}
          {reentry && recoveryFields.path && (
            <label>
              原文件名或路径关键词
              <input
                disabled={busy}
                value={recoveryPath}
                onChange={(e) => setRecoveryPath(e.target.value)}
              />
            </label>
          )}
          {reentry && (
            <button disabled={busy} onClick={() => void reenter()}>
              按重新填写的原输入同键重试
            </button>
          )}
          {last.current && (
            <button
              disabled={busy}
              onClick={() => {
                const v = last.current;
                if (v) void write(v.path, v.body);
              }}
            >
              同键重试相册修改
            </button>
          )}
        </div>
      )}
      <div className="toolbar">
        <button
          disabled={locked}
          onClick={() => {
            if (id) onNavigate("albums");
            else {
              void load(undefined);
            }
          }}
        >
          新建相册
        </button>
        <button disabled={locked} onClick={() => void list().catch(fail)}>
          刷新相册列表
        </button>
        <label>
          <input
            type="checkbox"
            checked={showArchived}
            disabled={locked}
            onChange={(e) => setShowArchived(e.target.checked)}
          />
          包括已归档
        </label>
      </div>
      <div className="album-list">
        {albums.map((a) => (
          <button
            disabled={locked}
            key={a.album_id}
            onClick={() => onNavigate(`albums/${a.album_id}`)}
          >
            {a.name} · {a.state === "ACTIVE" ? "动态" : "已归档"} ·
            数量待打开计算
          </button>
        ))}
        {nextList && (
          <button
            disabled={locked}
            onClick={() => void list(nextList).catch(fail)}
          >
            更多相册
          </button>
        )}
      </div>
      {(id || readIdentity.current) && !album && (
        <button
          disabled={busy || !!pending || loading}
          onClick={() => void load(id || readIdentity.current)}
        >
          {loading ? "读取相册定义中" : "重新读取相册定义"}
        </button>
      )}
      <div className="panel">
        <label>
          相册名称
          <input
            aria-label="相册名称"
            disabled={
              loading ||
              (!!(id || readIdentity.current) && !album) ||
              busy ||
              (!!pending && !reentry)
            }
            value={name}
            maxLength={100}
            onChange={(e) => {
              setDraftDirty(true);
              setName(e.target.value);
            }}
          />
        </label>
        <fieldset disabled={locked} className="album-scope-lock">
          <LibraryScope
            libraries={libraries}
            value={scope}
            label="相册图库范围"
            onApply={(v) => {
              setDraftDirty(true);
              setScope(v);
            }}
          />
        </fieldset>
        <select
          aria-label="相册标签范围"
          disabled={locked}
          value={labelScope}
          onChange={(e) => {
            setDraftDirty(true);
            setLabelScope(e.target.value as typeof labelScope);
          }}
        >
          <option value="EFFECTIVE">有效标签（含预测）</option>
          <option value="CONFIRMED">仅已确认</option>
          {modern && <option value="PREDICTED">仅模型判断</option>}
        </select>
        {album &&
          (album.definition.version === 1 ||
            (album.definition.version === 3 &&
              album.definition.query_schema_version === 2)) &&
          !upgrade &&
          source.modern && (
            <div className="panel">
              <p>此相册仍保留旧规则；升级需要重新预览并保存。</p>
              <button
                disabled={
                  locked || !album.scope_upgrade_suggestion?.prediction_scope
                }
                onClick={() => {
                  setPrediction(
                    album.scope_upgrade_suggestion!.prediction_scope!,
                  );
                  setUpgrade(true);
                }}
              >
                按原来源升级草稿
              </button>
              <button
                disabled={locked}
                onClick={() => {
                  setPrediction(allSources());
                  setUpgrade(true);
                }}
              >
                选择新来源范围升级
              </button>
            </div>
          )}
        {modern && (
          <SourceScope
            value={prediction}
            onChange={(v) => {
              setDraftDirty(true);
              setPrediction(v);
            }}
            labelScope={labelScope}
            onLabelScope={(s) => {
              setDraftDirty(true);
              setLabelScope(s as typeof labelScope);
            }}
            source={source}
            disabled={locked}
          />
        )}
        {!combinedMode && (
          <select
            aria-label="相册排序"
            disabled={locked}
            value={sort}
            onChange={(e) => {
              setDraftDirty(true);
              setSort(e.target.value as typeof sort);
            }}
          >
            <option value="imported_desc">最新导入优先</option>
            <option value="imported_asc">最早导入优先</option>
          </select>
        )}
        <label>
          <input
            type="checkbox"
            disabled={locked || combinedMode}
            checked={hidden}
            onChange={(e) => {
              setDraftDirty(true);
              setHidden(e.target.checked);
            }}
          />
          包括隐藏图片
        </label>
        {combinedSupported && (
          <label>
            <input
              type="checkbox"
              aria-label="保存基础与标签组合条件"
              checked={combinedMode}
              disabled={locked || album?.definition.version === 3}
              onChange={(e) => {
                setCombinedMode(e.target.checked);
                setHidden(false);
                setDraftDirty(true);
                setPreview(null);
              }}
            />
            保存基础与标签组合条件（新版本规则）
          </label>
        )}
        {combinedMode && (
          <fieldset disabled={locked}>
            <legend>相册基础条件</legend>
            <label>
              相册目录（留空不限）
              <input
                value={basic.directory || ""}
                onChange={(e) => {
                  setBasic({ ...basic, directory: e.target.value || null });
                  setDraftDirty(true);
                }}
              />
            </label>
            <label>
              <input
                type="checkbox"
                checked={basic.recursive}
                onChange={(e) => {
                  setBasic({ ...basic, recursive: e.target.checked });
                  setDraftDirty(true);
                }}
              />
              相册包含子目录
            </label>
            <BasicFilterFields
              draft={{ ...basic, library_ids: scope, sort }}
              libraries={libraries}
              showLibrary={false}
              setDraft={(q) => {
                setBasic(q);
                setSort(q.sort);
                setDraftDirty(true);
              }}
            />
            <p>
              基础条件与标签条件同时满足；标签留空时为纯基础动态相册，不依赖模型或标签模块。
            </p>
          </fieldset>
        )}
        <ConditionEditor
          predictionScope={prediction}
          modern={modern}
          key={album?.album_id || "new"}
          value={text}
          onChange={(v) => {
            setDraftDirty(true);
            setText(v);
          }}
          scope={labelScope}
          libraryIds={scope}
          label="相册条件"
          disabled={
            loading ||
            (!!(id || readIdentity.current) && !album) ||
            busy ||
            (!!pending && !reentry) ||
            !taxonomy
          }
          onError={fail}
        />
        <ConfirmedInitializationCard
          controller={init}
          scope={labelScope}
          navigate={onNavigate}
          chooseConfirmed={() => {
            setDraftDirty(true);
            setLabelScope("CONFIRMED");
            setPreview(null);
          }}
        />
        {taxonomy && source.loading && (
          <p role="status">正在确认模型来源状态，完成后可预览相册。</p>
        )}
        {taxonomy && !source.ready && !source.loading && source.error && (
          <p role="alert">
            模型来源状态读取失败：{source.error}。草稿保留，请重读后再预览。
            <button disabled={locked} onClick={() => source.refresh()}>
              重读模型来源状态
            </button>
          </p>
        )}
        {taxonomy && source.unsupported && (
          <p>当前服务使用旧单来源兼容查询。</p>
        )}
        <div className="toolbar">
          <button
            disabled={
              locked ||
              ((!combinedMode || Boolean(text.trim())) &&
                (!taxonomy || !source.ready)) ||
              !name.trim() ||
              (!combinedMode && !text.trim())
            }
            onClick={() => void prepare()}
          >
            预览相册规则
          </button>
          <button
            disabled={
              locked ||
              ((!combinedMode || Boolean(text.trim())) && !source.ready) ||
              !preview
            }
            onClick={() => {
              if (preview)
                void write(
                  album
                    ? `/api/albums/${album.album_id}/update`
                    : "/api/albums",
                  {
                    definition: preview.definition,
                    preview_token: preview.preview_token,
                    ...(album ? { expected_revision: album.revision } : {}),
                  },
                );
            }}
          >
            保存相册规则
          </button>
          {album && (
            <>
              <button
                disabled={locked || !name.trim()}
                onClick={() =>
                  void write(`/api/albums/${album.album_id}/update`, {
                    name,
                    expected_revision: album.revision,
                  })
                }
              >
                仅保存名称
              </button>
              <button
                disabled={locked}
                onClick={() =>
                  void write(
                    `/api/albums/${album.album_id}/${album.state === "ACTIVE" ? "archive" : "restore"}`,
                    { expected_revision: album.revision },
                  )
                }
              >
                {album.state === "ACTIVE" ? "归档相册" : "恢复相册"}
              </button>
              <button
                disabled={locked}
                onClick={() => void load(album?.album_id)}
              >
                刷新定义与版本
              </button>
              <button
                disabled={
                  locked ||
                  memberLoading ||
                  (!taxonomy &&
                    !(
                      album.definition.version === 3 &&
                      !album.definition.filter_expression.root
                    )) ||
                  album.state !== "ACTIVE" ||
                  album.reason_code === "QUERY_INVALID"
                }
                onClick={() => void members(album.album_id)}
              >
                刷新相册成员
              </button>
            </>
          )}
        </div>
        {preview && (
          <p role="status">
            {preview.count === null || preview.unknown_count === null
              ? "预览未完成计数；规则可保存，成员数量待刷新。"
              : `预览匹配 ${preview.count} 张 · 尚未判定 ${preview.unknown_count} 张；`}
            十分钟内保存，版本变化需重新预览。
          </p>
        )}
        {album && (
          <p>
            版本 {album.revision} · {album.state} · 固定规则不固定图片成员
          </p>
        )}
      </div>
      {items && (
        <>
          <p role="status">
            匹配 {items.count} 张 · 尚未判定 {items.unknown_count} 张 ·{" "}
            {items.scope_status} · 投影{" "}
            {items.projection_version?.slice(0, 8) || "未使用（基础规则）"}
          </p>
          {layered && (
            <ThumbnailSizeControl
              value={thumbnailSize}
              onChange={setThumbnailSize}
            />
          )}
          <div
            className="gallery"
            style={
              layered
                ? {
                    gridTemplateColumns: `repeat(auto-fill,minmax(min(100%,${thumbnailSize}px),1fr))`,
                  }
                : undefined
            }
          >
            {items.items.map((a) => (
              <article key={a.asset_id}>
                <button
                  className="asset"
                  data-asset-id={a.asset_id}
                  onClick={() =>
                    onOpen(
                      a,
                      album
                        ? {
                            kind: "SMART_ALBUM",
                            album_id: album.album_id,
                            expected_album_revision: items.album_revision,
                          }
                        : undefined,
                    )
                  }
                >
                  <div
                    className="thumb"
                    style={layered ? { height: thumbnailSize } : undefined}
                  >
                    {layered && album ? (
                      <RenditionImage
                        assetId={a.asset_id}
                        alt={a.display_name}
                        size={thumbnailSize}
                        origin={{
                          kind: "SMART_ALBUM",
                          album_id: album.album_id,
                          expected_album_revision: items.album_revision,
                        }}
                        dataKey={catalogKey}
                      />
                    ) : (
                      <PrivateImage assetId={a.asset_id} alt={a.display_name} />
                    )}
                  </div>
                  <span>{a.display_name}</span>
                </button>
                <ResultExplanation hit={a} />
              </article>
            ))}
          </div>
          {items.next_cursor && album && (
            <button
              disabled={locked || memberLoading}
              onClick={() => void members(album.album_id, items.next_cursor)}
            >
              更多相册图片
            </button>
          )}
        </>
      )}
    </section>
  );
}
function editableRuleText(definition: Definition): string | null {
  try {
    if (
      !definition ||
      !["EFFECTIVE", "CONFIRMED", "PREDICTED"].includes(
        definition.label_scope,
      ) ||
      !(
        definition.version === 3
          ? ["name", "imported", "modified", "bytes", "area"].flatMap((v) => [
              v + "_asc",
              v + "_desc",
            ])
          : ["imported_desc", "imported_asc"]
      ).includes(definition.sort) ||
      typeof definition.include_hidden !== "boolean" ||
      !["ALL_ENABLED", "FIXED_IDS"].includes(definition.library_scope.mode) ||
      !Array.isArray(definition.library_scope.ids) ||
      !definition.library_scope.ids.every((id) => typeof id === "string") ||
      definition.filter_expression.ast_version !== 1
    )
      return null;
    return render(definition.filter_expression.root);
  } catch {
    return null;
  }
}
function render(node: Expression["root"], depth = 0): string {
  if (node === null) return "";
  if (!node || typeof node !== "object" || depth > 16)
    throw new Error("Invalid rule shape");
  if (node.kind === "predicate") {
    if (typeof node.field !== "string" || typeof node.value !== "string")
      throw new Error("Invalid predicate shape");
    return node.field + ":" + JSON.stringify(node.value);
  }
  if (node.kind === "not") return "NOT (" + render(node.child, depth + 1) + ")";
  if (
    node.kind !== "group" ||
    !["AND", "OR"].includes(node.op) ||
    !Array.isArray(node.children) ||
    node.children.length > 128
  )
    throw new Error("Invalid group shape");
  return (
    "(" +
    node.children
      .map((child) => render(child, depth + 1))
      .join(" " + node.op + " ") +
    ")"
  );
}
