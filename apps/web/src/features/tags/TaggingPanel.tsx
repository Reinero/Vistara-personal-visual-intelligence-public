import { useEffect, useRef, useState } from "react";
import {
  APIError,
  Library,
  mutate,
  request,
  resolvePending,
} from "../../shared/api";
import { LibraryScope } from "../../shared/LibraryScope";
import { PrivateImage } from "../../shared/PrivateImage";
type Model = {
  fingerprint: string;
  tagger_id: string;
  revision: string;
  categories: string[];
  default_thresholds: Record<string, number>;
  label_manifest_hash: string;
  available: boolean;
};
type Profile = {
  profile_id: string;
  fingerprint: string;
  vocabulary_version: string;
};
type Run = {
  run_id: string;
  job_id: string;
  kind: string;
  state: string;
  error: { message: string } | null;
  profile_id: string | null;
  asset_count: number;
  checkpoint: { processed?: number; succeeded?: number; failed?: number };
};
type Selection = {
  selection_id: string;
  checksum: string;
  catalog_revision: number;
  count: number;
  excluded_count: number;
  estimated_output_bytes: number;
};
type Pending = { path: string; body: Record<string, unknown> };
const BOX = "pvi.tagging.pending";
export function TaggingPanel({
  libraries,
  onError,
  guard,
  catalogKey,
}: {
  catalogKey: string;
  libraries: Library[];
  onError: (e: unknown) => void;
  guard: (fn: (() => boolean) | null) => void;
}) {
  const [models, setModels] = useState<Model[]>([]),
    [profiles, setProfiles] = useState<Profile[]>([]),
    [runs, setRuns] = useState<Run[]>([]);
  const [vocab, setVocab] = useState<
    { version: string; label_manifest_hash: string }[]
  >([]);
  const [enabled, setEnabled] = useState(false),
    [execution, setExecution] = useState(false),
    [message, setMessage] = useState("");
  const [model, setModel] = useState(""),
    [profile, setProfile] = useState(""),
    [scope, setScope] = useState<string[]>([]),
    [mode, setMode] = useState("predict");
  const [selection, setSelection] = useState<Selection | null>(null),
    [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<Pending | null>(() => {
    const shared = JSON.parse(sessionStorage.getItem("pvi.pending") || "null");
    const saved = JSON.parse(sessionStorage.getItem(BOX) || "null");
    if (shared && saved && shared.path === saved.path) return saved;
    sessionStorage.removeItem(BOX);
    return null;
  });
  const [items, setItems] = useState<
      { asset_id: string; state: string; error_code: string | null }[]
    >([]),
    [selectedRun, setSelectedRun] = useState<Run | null>(null),
    [itemCursor, setItemCursor] = useState<string | null>(null);
  const [asset, setAsset] = useState<string | null>(null);
  const working = useRef(false),
    reading = useRef(false),
    alive = useRef(true),
    readEpoch = useRef(0),
    itemsEpoch = useRef(0);
  useEffect(() => {
    itemsEpoch.current++;
    setItems([]);
    setAsset(null);
    setSelection(null);
  }, [catalogKey]);
  const current = models.find((m) => m.fingerprint === model);
  const matching = vocab.find(
    (v) => v.label_manifest_hash === current?.label_manifest_hash,
  );
  const lock = busy || !!pending;
  useEffect(() => {
    guard(() => {
      if (
        working.current ||
        (sessionStorage.getItem(BOX) && sessionStorage.getItem("pvi.pending"))
      ) {
        setMessage("请先完成或查证标签操作");
        return false;
      }
      return true;
    });
    return () => guard(null);
  }, [guard]);
  useEffect(() => {
    return () => {
      alive.current = false;
      readEpoch.current++;
      itemsEpoch.current++;
    };
  }, []);
  function fail(e: unknown) {
    if (!alive.current) return;
    if (e instanceof APIError && e.code === "STALE_SESSION") return;
    setMessage((e as Error).message);
    if (e instanceof APIError && [401, 403].includes(e.status)) {
      setItems([]);
      setAsset(null);
      setSelection(null);
    }
    onError(e);
  }
  async function refresh() {
    if (reading.current) return;
    reading.current = true;
    const ticket = ++readEpoch.current;
    try {
      const state = await request<{
        enabled: boolean;
        execution_available: boolean;
        request_available: boolean;
      }>("/api/tags/prediction-settings");
      if (!alive.current || ticket !== readEpoch.current) return;
      setEnabled(state.enabled);
      setExecution(state.request_available);
      if (!state.enabled) return;
      const [m, p, v, r] = await Promise.all([
        request<{ items: Model[] }>("/api/tags/predictors"),
        request<{ items: Profile[] }>("/api/tags/prediction-profiles"),
        request<{ items: { version: string; label_manifest_hash: string }[] }>(
          "/api/tags/vocabularies",
        ),
        request<{ items: Run[] }>("/api/tags/prediction-runs"),
      ]);
      if (!alive.current || ticket !== readEpoch.current) return;
      setModels(m.items);
      setProfiles(p.items);
      setVocab(v.items);
      setRuns(r.items);
      setModel((old) => old || m.items[0]?.fingerprint || "");
      setProfile((old) => old || p.items[0]?.profile_id || "");
    } finally {
      reading.current = false;
    }
  }
  useEffect(() => {
    void refresh().catch(fail);
    const timer = setInterval(() => {
      if (!working.current) void refresh().catch(fail);
    }, 2500);
    return () => clearInterval(timer);
  }, []);
  async function perform(path: string, body: Record<string, unknown>) {
    if (working.current) return;
    working.current = true;
    setBusy(true);
    let confirmed = false;
    try {
      if (sessionStorage.getItem("pvi.pending") && !pending) {
        setMessage("请先查证上一次修改的结果");
        return;
      }
      sessionStorage.setItem(BOX, JSON.stringify({ path, body }));
      const result = await mutate<{ profile_id?: string }>(path, body);
      confirmed = true;
      sessionStorage.removeItem(BOX);
      setPending(null);
      setSelection(null);
      if (result.profile_id) setProfile(result.profile_id);
      await refresh();
      setMessage("标签操作已确认；原始结果与检索投影状态独立。");
    } catch (e) {
      if (sessionStorage.getItem("pvi.pending")) setPending({ path, body });
      else {
        sessionStorage.removeItem(BOX);
        setPending(null);
      }
      if (
        confirmed &&
        !(e instanceof APIError && [401, 403].includes(e.status))
      )
        setMessage("操作已确认，但状态刷新失败；请刷新读取，不要重复提交。");
      else fail(e);
    } finally {
      working.current = false;
      if (alive.current) setBusy(false);
    }
  }
  async function preview() {
    if (working.current) return;
    working.current = true;
    setBusy(true);
    setSelection(null);
    try {
      const result = await request<Selection>(
        "/api/tags/predictions/preview-selection",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            profile_id: mode === "predict" ? profile : null,
            library_scope: {
              mode: scope.length ? "FIXED_IDS" : "ALL_ENABLED",
              ids: scope,
            },
            include_hidden: false,
          }),
        },
      );
      if (alive.current) setSelection(result);
    } catch (e) {
      fail(e);
    } finally {
      working.current = false;
      if (alive.current) setBusy(false);
    }
  }
  async function inspect(run: Run, cursor: string | null = null) {
    const ticket = ++itemsEpoch.current;
    setSelectedRun(run);
    setAsset(null);
    if (!cursor) setItems([]);
    try {
      const result = await request<{
        items: typeof items;
        next_cursor: string | null;
      }>(
        `/api/tags/prediction-runs/${run.run_id}/items${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ""}`,
      );
      if (alive.current && ticket === itemsEpoch.current) {
        setItems((old) => (cursor ? [...old, ...result.items] : result.items));
        setItemCursor(result.next_cursor);
      }
    } catch (e) {
      if (ticket === itemsEpoch.current) fail(e);
    }
  }
  return (
    <section className="panel tagging-panel" aria-label="自动标签基础">
      <h2>自动标签 · M2-A</h2>
      <p>
        只读原图。结果保存为预测或未审核旧标签；发布、标签查询与纠错请进入标签工作台；智能相册由后续阶段启用。
      </p>
      {message && <p role="status">{message}</p>}
      {!enabled ? (
        <p>
          标签模块未启用。维护升级后启用 taxonomy；本地预测另需 vision_tagger。
        </p>
      ) : (
        <>
          {!execution && <p>预测模块关闭；已保存结果与旧标签导入仍可使用。</p>}
          <label>
            本地模型
            <select
              aria-label="本地模型"
              disabled={lock}
              value={model}
              onChange={(e) => setModel(e.target.value)}
            >
              <option value="">请选择已登记模型</option>
              {models.map((m) => (
                <option key={m.fingerprint} value={m.fingerprint}>
                  {m.tagger_id} · {m.revision}
                  {m.available ? "" : " · 不可用"}
                </option>
              ))}
            </select>
          </label>
          {!models.length && (
            <p>
              请通过维护命令登记本地模型与词汇包；这里不会下载或运行任意路径。
            </p>
          )}
          <button
            disabled={lock || !current || !matching}
            onClick={() =>
              current &&
              matching &&
              void perform("/api/tags/prediction-profiles", {
                tagger_fingerprint: current.fingerprint,
                vocabulary_pack_version: matching.version,
                policy: {
                  thresholds: current.default_thresholds,
                  enabled_categories: current.categories.filter(
                    (c) => !["artist", "meta", "provenance"].includes(c),
                  ),
                  mutual_exclusions: [],
                  margin: 0,
                },
              })
            }
          >
            使用模型默认策略创建草案
          </button>
          <label>
            处理方式
            <select
              aria-label="处理方式"
              disabled={lock}
              value={mode}
              onChange={(e) => {
                setMode(e.target.value);
                setSelection(null);
              }}
            >
              <option value="predict">本地自动预测</option>
              <option value="import">只读导入旧标签</option>
            </select>
          </label>
          {mode === "predict" && (
            <label>
              预测草案
              <select
                aria-label="预测草案"
                disabled={lock}
                value={profile}
                onChange={(e) => {
                  setProfile(e.target.value);
                  setSelection(null);
                }}
              >
                <option value="">请选择草案</option>
                {profiles.map((p) => (
                  <option key={p.profile_id} value={p.profile_id}>
                    {p.profile_id.slice(0, 8)} ·{" "}
                    {models.find((m) => m.fingerprint === p.fingerprint)
                      ?.tagger_id || p.fingerprint.slice(0, 8)}
                  </option>
                ))}
              </select>
            </label>
          )}
          <fieldset disabled={lock}>
            <LibraryScope
              libraries={libraries}
              value={scope}
              label="标签处理范围"
              onApply={(ids) => {
                setScope(ids);
                setSelection(null);
              }}
            />
          </fieldset>
          <button
            disabled={lock || (mode === "predict" && (!execution || !profile))}
            onClick={() => void preview()}
          >
            预览处理范围
          </button>
          {selection && (
            <div>
              <p>
                将处理 {selection.count} 张，排除 {selection.excluded_count}{" "}
                张。固定当前范围，不回写原图。预计新增结果空间上限约{" "}
                {(selection.estimated_output_bytes / 1024 / 1024).toFixed(1)}{" "}
                MiB（未扣缓存复用）。
              </p>
              <button
                disabled={lock}
                onClick={() =>
                  void perform(
                    mode === "predict"
                      ? "/api/tags/prediction-runs"
                      : "/api/tags/legacy-import-runs",
                    mode === "predict"
                      ? {
                          selection_id: selection.selection_id,
                          profile_id: profile,
                          expected_catalog_revision: selection.catalog_revision,
                        }
                      : {
                          selection_id: selection.selection_id,
                          formats: ["XMP", "IPTC"],
                        },
                  )
                }
              >
                确认并开始{mode === "predict" ? "预测" : "只读导入"}
              </button>
              <button disabled={lock} onClick={() => setSelection(null)}>
                取消预览
              </button>
            </div>
          )}
          <button disabled={lock} onClick={() => void refresh().catch(fail)}>
            刷新标签任务
          </button>
          {runs.map((r) => (
            <article
              className="panel"
              key={r.run_id}
              data-run-id={r.run_id}
              data-profile-id={r.profile_id || ""}
            >
              <h3>
                {r.kind.endsWith("predict") ? "预测" : "旧标签导入"} · {r.state}
              </h3>
              <p>
                任务 {r.run_id.slice(0, 8)} ·{" "}
                {r.profile_id
                  ? `草案 ${r.profile_id.slice(0, 8)}`
                  : "旧标签导入，无预测草案"}
              </p>
              <p>
                {r.checkpoint.processed || 0}/{r.asset_count} · 成功{" "}
                {r.checkpoint.succeeded || 0} · 失败 {r.checkpoint.failed || 0}
              </p>
              {r.error && <p>{r.error.message}</p>}
              <p>此处保存原始预测；检索生效状态请查看标签工作台。</p>
              <button onClick={() => void inspect(r)}>查看处理结果</button>
              {["QUEUED", "RUNNING"].includes(r.state) && (
                <button
                  disabled={lock}
                  onClick={() =>
                    void perform(`/api/jobs/${r.job_id}/cancel`, {})
                  }
                >
                  取消标签任务
                </button>
              )}
              {["FAILED", "PARTIAL", "CANCELLED"].includes(r.state) && (
                <button
                  disabled={lock || (r.kind.endsWith("predict") && !execution)}
                  onClick={() =>
                    void perform(`/api/jobs/${r.job_id}/retry`, {})
                  }
                >
                  恢复原输入任务
                </button>
              )}
            </article>
          ))}
          {selectedRun && (
            <div aria-label="标签处理结果">
              <h3>处理结果 · {selectedRun.run_id.slice(0, 8)}</h3>
              {items.map((i) => (
                <button key={i.asset_id} onClick={() => setAsset(i.asset_id)}>
                  {i.asset_id.slice(0, 8)} · {i.state}
                  {i.error_code && ` · ${i.error_code}`}
                </button>
              ))}
              {itemCursor && (
                <button onClick={() => void inspect(selectedRun, itemCursor)}>
                  更多处理结果
                </button>
              )}
              {asset && (
                <TagOutput
                  key={asset + selectedRun.profile_id}
                  assetId={asset}
                  profileId={selectedRun.profile_id}
                  onError={fail}
                />
              )}
            </div>
          )}
        </>
      )}
      {pending && (
        <div role="alert">
          <p>标签操作结果未知，请查证或同键重试。</p>
          <button
            disabled={busy}
            onClick={() => {
              setBusy(true);
              void resolvePending()
                .then((r) => {
                  if (["FOUND", "NONE"].includes(r.state)) {
                    sessionStorage.removeItem(BOX);
                    setPending(null);
                    setSelection(null);
                    void refresh().catch(fail);
                    setMessage("已查证标签操作");
                  } else setMessage("尚无回执，请重试原操作");
                })
                .catch(fail)
                .finally(() => setBusy(false));
            }}
          >
            查证标签操作
          </button>
          <button
            disabled={busy}
            onClick={() => void perform(pending.path, pending.body)}
          >
            重试原标签操作
          </button>
        </div>
      )}
    </section>
  );
}
function TagOutput({
  assetId,
  profileId,
  onError,
}: {
  assetId: string;
  profileId: string | null;
  onError: (e: unknown) => void;
}) {
  const [data, setData] = useState<{
      predicted: { name: string; score: number }[];
      legacy_observations: { raw_tag: string }[];
      coverage: string;
      next_cursor: string | null;
    } | null>(null),
    [error, setError] = useState("");
  const alive = useRef(true),
    reading = useRef(false);
  async function load(cursor: string | null = null) {
    if (reading.current) return;
    reading.current = true;
    setError("");
    try {
      const r = await request<NonNullable<typeof data>>(
        `/api/assets/${assetId}/tags?limit=20${profileId ? `&profile_id=${profileId}` : ""}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
      );
      if (alive.current)
        setData((old) =>
          cursor && old
            ? {
                ...r,
                predicted: [...old.predicted, ...r.predicted],
                legacy_observations: [
                  ...old.legacy_observations,
                  ...r.legacy_observations,
                ],
              }
            : r,
        );
    } catch (e) {
      if (alive.current) {
        setError((e as Error).message);
        setData(null);
        onError(e);
      }
    } finally {
      reading.current = false;
    }
  }
  useEffect(() => {
    void load();
    return () => {
      alive.current = false;
    };
  }, []);
  return (
    <div>
      <div className="annotation-mini">
        <PrivateImage assetId={assetId} alt="标签结果图片" />
      </div>
      {error && (
        <div role="alert">
          <p>{error}</p>
          <button onClick={() => void load()}>重新读取标签</button>
        </div>
      )}
      {data && (
        <>
          <p>处理状态：{data.coverage} · 尚未发布检索</p>
          {data.predicted.map((t) => (
            <p key={t.name}>
              {t.name} · 预测分数 {t.score.toFixed(3)}
            </p>
          ))}
          {data.legacy_observations.map((t, i) => (
            <p key={i}>{t.raw_tag} · 旧标签，未审核/来源未知</p>
          ))}
          {data.next_cursor && (
            <button onClick={() => void load(data.next_cursor)}>
              更多标签
            </button>
          )}
        </>
      )}
    </div>
  );
}
