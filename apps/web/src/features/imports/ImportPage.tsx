import { useEffect, useRef, useState } from "react";
import {
  APIError,
  Asset,
  Library,
  canonical,
  importLibraryFromURL,
  request,
  resolvePending,
} from "../../shared/api";
import { savedOperation } from "../../shared/savedOperation";
import { ScopeEditor } from "./ScopeEditor";
import { ImportHistory, ImportItems } from "./ImportLists";
import { SourceFailures } from "./SourceFailures";
import { recoveryAdvice } from "./recovery";
import {
  Batch,
  Context,
  Options,
  Preparation,
  Selection,
  bytes,
  emptySelection,
  label,
  running,
} from "./types";

const BOX = "pvi.import.pending";
type Operation = { path: string; body?: object };
type Receipt = { batch_id?: string; preparation_id?: string };
function restored(): Operation | null {
  try {
    const m = JSON.parse(sessionStorage.getItem(BOX) || "null"),
      p = JSON.parse(sessionStorage.getItem("pvi.pending") || "null");
    return m?.path === p?.path ? m : null;
  } catch {
    return null;
  }
}
export function ImportPage({
  route,
  libraries,
  onNavigate,
  onRegister,
  onOpen,
  onError,
  guard,
}: {
  route: string;
  libraries: Library[];
  onNavigate: (p: string) => void;
  onRegister: () => void;
  onOpen: (a: Asset) => void;
  onError: (e: unknown) => void;
  guard: (fn: (() => boolean) | null) => void;
}) {
  const parts = route.split("/"),
    prepId = parts[1] === "prepare" ? parts[2] : null;
  const batchId =
    parts[1] && parts[1] !== "prepare" && parts[1] !== "history"
      ? parts[1]
      : null;
  const [libraryId, setLibrary] = useState(""),
    [selection, setSelection] = useState<Selection>(emptySelection);
  const [prep, setPrep] = useState<Preparation | null>(null),
    [batch, setBatch] = useState<Batch | null>(null);
  const [options, setOptions] = useState<Options | null>(null),
    [chosen, setChosen] = useState<Context | null>(null);
  const [confirm, setConfirm] = useState(false),
    [tagConfirm, setTagConfirm] = useState(false);
  const [busy, setBusy] = useState(false),
    [readable, setReadable] = useState(false),
    [reconnecting, setReconnecting] = useState(false),
    [loading, setLoading] = useState(false);
  const [error, setError] = useState(""),
    [message, setMessage] = useState("");
  const [pending, setPending] = useState<Operation | null>(restored),
    [view, setView] = useState("files"),
    [itemState, setItemState] = useState(""),
    [itemError, setItemError] = useState("");
  const lock = useRef(false),
    ticket = useRef(0),
    flight = useRef<{ route: string; ticket: number } | null>(null),
    initialized = useRef<string | null>(null),
    currentRoute = useRef(route),
    bodyRef = useRef<object | null>(null),
    mounted = useRef(true);
  currentRoute.current = route;
  const focus = useRef<HTMLParagraphElement>(null),
    title = useRef<HTMLHeadingElement>(null);
  const otherPending =
    Boolean(sessionStorage.getItem("pvi.pending")) && !pending;
  const blocked = busy || Boolean(pending) || otherPending;
  const handoffLibrary = useRef(
    importLibraryFromURL(window.location.pathname, window.location.search),
  );
  const handoffConsumed = useRef(false);
  const [handoffNotice, setHandoffNotice] = useState("");
  function fail(e: unknown) {
    if (e instanceof APIError && e.code === "STALE_SESSION") return;
    setError(`${(e as APIError).code || "ERROR"} · ${(e as Error).message}`);
    onError(e);
  }
  async function refresh() {
    if (flight.current?.route === route) return;
    const own = ++ticket.current,
      key = route;
    flight.current = { route: key, ticket: own };
    setLoading(true);
    try {
      const [o, data] = await Promise.all([
        request<Options>("/api/ingest/options"),
        prepId
          ? request<Preparation>(`/api/ingest/preparations/${prepId}`)
          : batchId
            ? request<Batch>(`/api/ingest/batches/${batchId}`)
            : Promise.resolve(null),
      ]);
      if (
        own !== ticket.current ||
        key !== currentRoute.current ||
        !mounted.current
      )
        return;
      setOptions(o);
      setReadable(true);
      setReconnecting(false);
      setError("");
      if (prepId && data) {
        const p = data as Preparation;
        setPrep(p);
        if (initialized.current !== route) {
          setLibrary(p.library_id);
          setSelection(p.selection);
          initialized.current = route;
        }
      }
      if (batchId && data) setBatch(data as Batch);
    } catch (e) {
      if (
        own === ticket.current &&
        key === currentRoute.current &&
        mounted.current
      ) {
        setReadable(false);
        setReconnecting(
          e instanceof APIError &&
            (e.code === "CONNECTION_LOST" || e.status >= 500),
        );
        setOptions(null);
        fail(e);
      }
    } finally {
      if (flight.current?.ticket === own) flight.current = null;
      if (own === ticket.current && mounted.current) setLoading(false);
    }
  }
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      ticket.current++;
      flight.current = null;
    };
  }, []);
  useEffect(() => {
    setPrep(null);
    setBatch(null);
    setOptions(null);
    setReadable(false);
    setReconnecting(false);
    setChosen(null);
    setConfirm(false);
    setTagConfirm(false);
    setView("files");
    setItemState("");
    setItemError("");
    setError("");
    initialized.current = null;
    void refresh();
    requestAnimationFrame(() => title.current?.focus());
    return () => {
      ticket.current++;
      flight.current = null;
    };
  }, [route]);
  useEffect(() => {
    const requested = handoffLibrary.current;
    if (!requested || handoffConsumed.current) return;
    // A launcher handoff is only an initial draft, never a replacement for
    // durable preparation state, an unknown write, or edits made in this page.
    if (
      route !== "imports" ||
      pending ||
      otherPending ||
      libraryId ||
      canonical(selection) !== canonical(emptySelection())
    ) {
      handoffConsumed.current = true;
      return;
    }
    const target = libraries.find((l) => l.library_id === requested);
    if (!target) {
      if (readable && libraries.length) {
        handoffConsumed.current = true;
        setHandoffNotice(
          "启动入口选择的图库当前不可用，请重新选择；没有扫描或导入图片。",
        );
      }
      return;
    }
    handoffConsumed.current = true;
    if (!target.enabled) {
      setHandoffNotice(
        "启动入口选择的图库已停用，请重新选择；没有扫描或导入图片。",
      );
      return;
    }
    setLibrary(requested);
    setSelection({
      ...emptySelection(),
      include: [{ relative_path: "", kind: "DIRECTORY", recursive: false }],
    });
    setHandoffNotice(
      "已选择“" +
        target.display_name +
        "”的当前文件夹（不含子目录）。尚未开始预检、入库或打标；请先核对范围，再点击“预检所选范围”。",
    );
  }, [route, libraries, readable, pending, otherPending, libraryId, selection]);
  const active = Boolean(
    (prep && (running(prep.state) || prep.state === "READY")) ||
    (batch &&
      (running(batch.state) ||
        running(batch.tagging_state) ||
        running(batch.publication_state))),
  );
  useEffect(() => {
    if (((!active || !readable) && !reconnecting) || busy) return;
    const timer = setInterval(() => void refresh(), reconnecting ? 5000 : 1500);
    return () => clearInterval(timer);
  }, [active, readable, reconnecting, busy, route]);
  useEffect(() => {
    const focusRefresh = () => {
      if (!lock.current) void refresh();
    };
    window.addEventListener("focus", focusRefresh);
    window.addEventListener("online", focusRefresh);
    return () => {
      window.removeEventListener("focus", focusRefresh);
      window.removeEventListener("online", focusRefresh);
    };
  }, [route]);
  useEffect(() => {
    const fn = () => {
      if (lock.current) return false;
      if (pending) {
        setMessage("请先查证或恢复当前导入操作，再离开此页。");
        return false;
      }
      return true;
    };
    guard(fn);
    const before = (e: BeforeUnloadEvent) => {
      if (lock.current || pending) {
        e.preventDefault();
      }
    };
    window.addEventListener("beforeunload", before);
    return () => {
      guard(null);
      window.removeEventListener("beforeunload", before);
    };
  }, [pending, guard]);
  const stale = Boolean(
    prep &&
    (prep.library_id !== libraryId ||
      canonical(prep.selection) !== canonical(selection)),
  );
  const lib = libraries.find((l) => l.library_id === libraryId);
  const f = selection.filters;
  const validation = !lib?.enabled
    ? "请选择启用的图库"
    : !selection.include.length
      ? "请至少选择一个文件或目录"
      : selection.include.length + selection.exclude.length > 200
        ? "最多200个包含/排除项"
        : !f.extensions.length
          ? "请至少选择一种格式"
          : !Number.isSafeInteger(f.min_bytes) ||
              f.min_bytes < 0 ||
              (f.max_bytes !== null &&
                (!Number.isSafeInteger(f.max_bytes) ||
                  f.max_bytes < f.min_bytes))
            ? "文件字节范围无效"
            : options &&
                ((f.max_bytes ?? options.max_bytes) > options.max_bytes ||
                  f.min_bytes > options.max_bytes)
              ? "文件大小超过当前安全上限"
              : f.modified_from &&
                  f.modified_before &&
                  f.modified_from >= f.modified_before
                ? "修改时间起点必须早于终点"
                : "";
  const sourceStale = Boolean(
    chosen &&
    options &&
    canonical(chosen) !== canonical(options.source_context),
  );
  function navigate(page: string) {
    if (lock.current || pending) {
      setMessage("请先查证或恢复当前导入操作，再离开此页。");
      return;
    }
    onNavigate(page);
  }
  function accepted(result: Receipt) {
    setPending(null);
    setMessage("操作已保存；请以批次状态为准。");
    setConfirm(false);
    setTagConfirm(false);
    if (result.batch_id) onNavigate(`imports/${result.batch_id}`);
    else if (result.preparation_id)
      onNavigate(`imports/prepare/${result.preparation_id}`);
  }
  async function write(path: string, body: object) {
    if (lock.current) return;
    if (sessionStorage.getItem("pvi.pending") && !pending) {
      setMessage("其他页面有待确认操作，请先查证。");
      return;
    }
    lock.current = true;
    ticket.current++;
    flight.current = null;
    setBusy(true);
    setError("");
    if (!sessionStorage.getItem("pvi.pending")) bodyRef.current = body;
    const metadata: Operation =
      path === "/api/ingest/preparations" ? { path } : { path, body };
    try {
      const outcome = await savedOperation<Receipt, Operation>({
        path,
        body,
        storageKey: BOX,
        metadata,
        confirmed: accepted,
        refresh: async () => {
          if (currentRoute.current === route) await refresh();
        },
      });
      if (!mounted.current) return;
      if (outcome.state === "UNKNOWN") {
        setPending(outcome.metadata);
        setMessage("提交结果待确认，请查证或重试原操作。");
      } else if (outcome.state === "REJECTED") {
        setPending(null);
        setMessage("操作未保存；请核对最新状态和错误。");
        await refresh();
      } else if (outcome.state === "REFRESH_FAILED")
        setMessage("操作已保存，但读取失败；请刷新状态，不要重复提交。");
      if (outcome.state !== "SAVED") fail(outcome.error);
    } finally {
      lock.current = false;
      if (mounted.current) {
        setBusy(false);
        requestAnimationFrame(() => focus.current?.focus());
      }
    }
  }
  async function resolve() {
    if (lock.current) return;
    lock.current = true;
    setBusy(true);
    try {
      const result = (await resolvePending()) as {
        state: string;
        result?: Receipt;
      };
      if (!mounted.current) return;
      if (result.state === "FOUND" && result.result) {
        sessionStorage.removeItem(BOX);
        accepted(result.result);
        await refresh();
      } else
        setMessage(
          "尚未查到回执，不代表未提交。请以原输入重试；不要创建新请求。",
        );
    } catch (e) {
      if (mounted.current) fail(e);
    } finally {
      lock.current = false;
      if (mounted.current) setBusy(false);
    }
  }
  function prepare() {
    if (validation) return;
    void write("/api/ingest/preparations", {
      library_id: libraryId,
      expected_library_revision: lib!.revision,
      selection,
    });
  }
  function modeBody() {
    return chosen
      ? { mode: "IMPORT_AND_TAGS", expected_source_context: chosen }
      : { mode: "IMPORT_ONLY" };
  }
  return (
    <section className="import-page" aria-label="范围导入工作区">
      <h2 ref={title} tabIndex={-1}>
        范围导入
      </h2>
      <div className="toolbar">
        <button disabled={busy} onClick={() => navigate("imports")}>
          新建范围导入
        </button>
        <button disabled={busy} onClick={() => navigate("imports/history")}>
          导入批次历史
        </button>
        <button disabled={busy || loading} onClick={() => void refresh()}>
          刷新导入状态
        </button>
      </div>
      <p>只读原图 · 固定本次清单 · 人工仅少量纠错</p>
      {handoffNotice && route === "imports" && (
        <p role="status">{handoffNotice}</p>
      )}
      {error && <p role="alert">{error}</p>}
      {message && (
        <p role="status" tabIndex={-1} ref={focus}>
          {message}
        </p>
      )}
      {loading && <p role="status">正在读取导入状态…</p>}
      {!readable && !loading && <p>状态读取失败，修改已锁定。请刷新后继续。</p>}
      {reconnecting && (
        <p role="status">
          连接中断，后台状态待查询。正在自动重新读取；不会自动重发导入或打标操作。
        </p>
      )}
      {otherPending && (
        <p role="alert">其他页面有待确认操作，请先返回原页面查证。</p>
      )}
      {pending && (
        <div className="panel">
          <h3>提交结果待确认</h3>
          <button disabled={busy} onClick={() => void resolve()}>
            查证导入操作
          </button>
          {(pending.body || bodyRef.current) && (
            <button
              disabled={busy}
              onClick={() =>
                void write(pending.path, pending.body || bodyRef.current!)
              }
            >
              重试原导入操作
            </button>
          )}
          {!pending.body && !bodyRef.current && (
            <p>
              原预检选择未存入浏览器。查证无回执后，请在新建页重新填写原选择，点击“重试原预检”；服务端仍核验原请求hash/key。
            </p>
          )}
        </div>
      )}
      {route === "imports/history" ? (
        <ImportHistory
          libraries={libraries}
          onNavigate={navigate}
          onError={fail}
        />
      ) : batchId ? (
        batch && (
          <>
            <div className="panel">
              <h3>导入批次 {batch.batch_id}</h3>
              <p>
                图库：
                {libraries.find((l) => l.library_id === batch.library_id)
                  ?.display_name || batch.library_id}
              </p>
              <p>
                包含：
                {batch.selection.include
                  .map(
                    (n) =>
                      `${n.relative_path || "根目录"}${n.recursive ? "（递归）" : ""}`,
                  )
                  .join("、")}
                ；排除：
                {batch.selection.exclude
                  .map((n) => n.relative_path || "根目录")
                  .join("、") || "无"}
              </p>
              <div className="scope-stages" aria-live="polite">
                <div>
                  <h4>入库</h4>
                  <p>{label(batch.ingest_state)}</p>
                  <p>
                    {batch.counts.succeeded}/{batch.counts.total_paths} 成功路径
                    · {batch.counts.unique_assets} 张去重图片 ·{" "}
                    {batch.counts.failed} 失败 · {batch.counts.unprocessed}{" "}
                    未处理
                  </p>
                </div>
                <div>
                  <h4>模型处理</h4>
                  <p>{label(batch.tagging_state)}</p>
                  {batch.source_progress?.map((m) => (
                    <div key={m.source_id}>
                      <p>
                        {batch.source_names?.[m.source_id] ||
                          options?.source_names[m.source_id] ||
                          m.source_id}
                        ：{label(m.state)}，成功{m.succeeded_pairs} / 复用
                        {m.reused_pairs} / 失败{m.failed_pairs} / 未处理
                        {m.pending_pairs}
                      </p>
                      {m.error_code && (
                        <p role="alert">
                          <code>{m.error_code}</code> ·{" "}
                          {recoveryAdvice(m.error_code)}
                        </p>
                      )}
                      {m.job_id &&
                        (m.failed_pairs > 0 ||
                          ["FAILED", "PARTIAL", "CANCELLED"].includes(
                            m.state,
                          )) && (
                          <SourceFailures
                            key={m.job_id}
                            jobId={m.job_id}
                            onOpen={onOpen}
                            revision={`${m.state}:${m.failed_pairs}:${m.pending_pairs}`}
                          />
                        )}
                    </div>
                  ))}
                </div>
                <div>
                  <h4>检索可用</h4>
                  <p>{label(batch.publication_state)}</p>
                </div>
              </div>
              {(batch.error_code || batch.tag_error_code) && (
                <div role="alert">
                  <p>
                    {batch.error_code} {batch.tag_error_code}
                  </p>
                  {batch.error_code && (
                    <p>{recoveryAdvice(batch.error_code)}</p>
                  )}
                  {batch.tag_error_code &&
                    batch.tag_error_code !== batch.error_code && (
                      <p>{recoveryAdvice(batch.tag_error_code)}</p>
                    )}
                </div>
              )}
              {!!batch.tag_exclusions?.length && (
                <p>
                  标签排除：
                  {batch.tag_exclusions.map((x) => x.reason).join("、")}
                  ；不会绕过隐藏或TEST身份保护。
                </p>
              )}
              {batch.cancel_requested && (
                <p>
                  {running(batch.state) ? "取消中，等待安全边界" : "取消已记录"}
                  ；已入库、计算和发布的结果不撤回。
                </p>
              )}
              <div className="toolbar">
                <button
                  disabled={
                    blocked ||
                    !readable ||
                    !batch.available_actions.cancel.allowed
                  }
                  onClick={() =>
                    void write(`/api/ingest/batches/${batchId}/cancel`, {
                      expected_revision: batch.revision,
                    })
                  }
                >
                  取消本批未完成任务
                </button>
                <button
                  disabled={
                    blocked ||
                    !readable ||
                    !batch.available_actions.retry.allowed
                  }
                  onClick={() =>
                    void write(`/api/ingest/batches/${batchId}/retry`, {
                      expected_revision: batch.revision,
                    })
                  }
                >
                  重试本批未完成项
                </button>
                <button
                  disabled={
                    blocked ||
                    !readable ||
                    running(batch.state) ||
                    !batch.counts.succeeded ||
                    !options?.source_context ||
                    options.auto_process_new
                  }
                  onClick={() => {
                    setChosen(options!.source_context);
                    setTagConfirm(true);
                  }}
                >
                  使用当前来源处理本批成功图片
                </button>
                <button
                  disabled={busy}
                  onClick={() =>
                    onNavigate(`imports/prepare/${batch.preparation_id}`)
                  }
                >
                  查看原预检与筛选
                </button>
              </div>
              <p>
                重试沿用本批固定清单和原来源，只恢复未完成项；已成功入库和已完成预测保留。新文件或内容版本需要重新预检。
              </p>
              {batch.available_actions.retry.reason_code && (
                <p>
                  重试不可用：{batch.available_actions.retry.reason_code}。
                  {recoveryAdvice(batch.available_actions.retry.reason_code)}
                </p>
              )}
              {tagConfirm && (
                <div className="panel">
                  <h4>确认新的标签处理意图</h4>
                  <p>
                    只使用本批固定成功集合，不重新发现文件。
                    {chosen?.members.length} 个来源，集合代{" "}
                    {chosen?.activation_revision}。
                  </p>
                  <p>
                    {chosen?.members
                      .map(
                        (m) =>
                          options?.source_names[m.source_id] || m.source_id,
                      )
                      .join(" + ")}
                  </p>
                  <button
                    disabled={
                      blocked ||
                      !readable ||
                      sourceStale ||
                      options?.auto_process_new
                    }
                    onClick={() =>
                      void write(`/api/ingest/batches/${batchId}/tag`, {
                        expected_revision: batch.revision,
                        expected_source_context: chosen,
                      })
                    }
                  >
                    确认当前来源处理
                  </button>
                  <button disabled={busy} onClick={() => setTagConfirm(false)}>
                    返回批次
                  </button>
                </div>
              )}
            </div>
            <div className="panel">
              <h3>本批结果</h3>
              <details>
                <summary>使用问题与批次诊断</summary>
                <p>
                  标签问题请打开本批图片，在详情进入“模型对比与反馈”，选择“使用问题”或少量纠错。批次诊断可复制到反馈正文，不包含原图、原路径或标签内容；没有成功图片时可将诊断提供给本地支持，不伪造已提交反馈。
                </p>
                <pre className="scope-diagnostic">{`batch_id=${batch.batch_id}\ningest=${batch.ingest_state}\ntagging=${batch.tagging_state}\npublication=${batch.publication_state}\nerror=${batch.error_code || batch.tag_error_code || "NONE"}`}</pre>
                <button
                  onClick={() => {
                    void navigator.clipboard
                      .writeText(
                        `batch_id=${batch.batch_id}; ingest=${batch.ingest_state}; tagging=${batch.tagging_state}; publication=${batch.publication_state}; error=${batch.error_code || batch.tag_error_code || "NONE"}`,
                      )
                      .then(() =>
                        setMessage(
                          "批次诊断已复制；可在图片的使用问题反馈中粘贴并补充现象，尚未提交反馈。",
                        ),
                      )
                      .catch(() =>
                        setMessage("剪贴板不可用，请选择上方诊断文字复制。"),
                      );
                  }}
                >
                  复制本批诊断
                </button>
              </details>
              <div className="toolbar">
                <label>
                  结果视图
                  <select
                    value={view}
                    onChange={(e) => setView(e.target.value)}
                  >
                    <option value="files">文件与失败项</option>
                    <option value="assets">本批成功图片</option>
                  </select>
                </label>
                {view === "files" && (
                  <>
                    <label>
                      文件状态
                      <select
                        aria-label="文件状态"
                        value={itemState}
                        onChange={(e) => setItemState(e.target.value)}
                      >
                        <option value="">全部</option>
                        <option value="SUCCEEDED">成功</option>
                        <option value="FAILED">失败</option>
                        <option value="UNPROCESSED">未处理</option>
                      </select>
                    </label>
                    <label>
                      错误码筛选
                      <input
                        value={itemError}
                        onChange={(e) => setItemError(e.target.value.trim())}
                      />
                    </label>
                  </>
                )}
              </div>
              <p>
                文件内容已变化需重新预检；原文件损坏/超限需处理后再选择。隐藏或不可读图片不会显示预览。
              </p>
              <ImportItems
                path={`/api/ingest/batches/${batchId}/items?view=${view}${view === "files" && itemState ? `&state=${itemState}` : ""}${view === "files" && itemError ? `&error_code=${encodeURIComponent(itemError)}` : ""}`}
                refreshKey={batch.result_id || ""}
                onError={fail}
                onOpen={onOpen}
              />
            </div>
          </>
        )
      ) : (
        <>
          <ScopeEditor
            libraries={libraries}
            libraryId={libraryId}
            setLibrary={(id) => {
              setHandoffNotice("");
              setLibrary(id);
              setSelection(emptySelection());
              setConfirm(false);
            }}
            value={selection}
            onChange={(s) => {
              setHandoffNotice("");
              setSelection(s);
              setConfirm(false);
            }}
            disabled={busy || Boolean(pending?.body) || otherPending}
            onRegister={() => {
              if (!pending) onRegister();
              else setMessage("请先恢复待确认的预检。");
            }}
            onError={fail}
          />
          {validation && <p role="alert">{validation}</p>}
          <button
            className="primary"
            disabled={
              busy ||
              Boolean(validation) ||
              !readable ||
              Boolean(pending && pending.path !== "/api/ingest/preparations") ||
              otherPending
            }
            onClick={prepare}
          >
            {pending ? "重试原预检" : "预检所选范围"}
          </button>
          <p>
            预检枚举并计算指纹，不解码、不入库、不推理。安全上限：
            {options ? bytes(options.max_bytes) : "读取中"}/单文件。
          </p>
          {prep && (
            <div className="panel">
              <h3>持久预检 · {label(prep.state)}</h3>
              <p>预检ID：{prep.preparation_id}</p>
              <p aria-live="polite">
                已遍历 {prep.counts.enumerated || 0} · 固定候选{" "}
                {prep.counts.hashed || 0} · 已读{" "}
                {bytes(prep.counts.read_bytes || 0)}
              </p>
              {Object.entries(prep.counts.skipped_by_reason || {}).map(
                ([reason, count]) => (
                  <p key={reason}>
                    {reason}：{count}
                  </p>
                ),
              )}
              {prep.error && (
                <p role="alert">
                  {prep.error.code} · {prep.error.message}
                </p>
              )}
              {prep.expires_at && (
                <p>
                  首次接受有效期至{" "}
                  {new Date(prep.expires_at * 1000).toLocaleString()}
                </p>
              )}
              {stale && (
                <p role="alert">选择已改变，旧预检已过时。请重新预检。</p>
              )}
              {prep.accepted_batch_id ? (
                <button
                  disabled={busy}
                  onClick={() =>
                    onNavigate(`imports/${prep.accepted_batch_id}`)
                  }
                >
                  打开已接受批次
                </button>
              ) : (
                <>
                  <button
                    disabled={
                      blocked ||
                      !readable ||
                      !prep.available_actions.cancel.allowed
                    }
                    onClick={() =>
                      void write(`/api/ingest/preparations/${prepId}/cancel`, {
                        expected_revision: prep.revision,
                      })
                    }
                  >
                    取消预检
                  </button>
                  <label>
                    <input
                      type="checkbox"
                      checked={Boolean(chosen)}
                      disabled={blocked || !options?.source_context}
                      onChange={(e) => {
                        setChosen(
                          e.target.checked ? options!.source_context : null,
                        );
                        setConfirm(false);
                      }}
                    />
                    导入后使用当前模型打标
                  </label>
                  {chosen && (
                    <p>
                      {chosen.members.length} 个来源：
                      {chosen.members
                        .map(
                          (m) =>
                            options?.source_names[m.source_id] || m.source_id,
                        )
                        .join(" + ")}
                      ；集合代 {chosen.activation_revision}
                      。资源估算未测，接受时再次校验权重与运行依赖。
                    </p>
                  )}
                  {!chosen && <p>仅导入，不产生标签或语义索引任务。</p>}
                  <button
                    disabled={
                      blocked ||
                      !readable ||
                      stale ||
                      sourceStale ||
                      Boolean(validation) ||
                      !prep.available_actions.accept.allowed ||
                      !prep.counts.hashed ||
                      options?.auto_process_new
                    }
                    onClick={() => setConfirm(true)}
                  >
                    确认导入 {prep.counts.hashed || 0} 个候选文件
                  </button>
                  {confirm && (
                    <div className="panel">
                      <h4>核对本次固定清单</h4>
                      <p>
                        {lib?.display_name} · {prep.counts.hashed} 个候选 ·{" "}
                        {bytes(prep.counts.read_bytes || 0)} ·{" "}
                        {chosen ? "导入并打标" : "仅导入"} · 清单{" "}
                        {prep.manifest_hash.slice(0, 12)}
                      </p>
                      <p>文件版本变化会失败并保留原因；不包含以后新增文件。</p>
                      <button
                        className="primary"
                        disabled={
                          blocked ||
                          !readable ||
                          stale ||
                          sourceStale ||
                          !prep.available_actions.accept.allowed ||
                          options?.auto_process_new
                        }
                        onClick={() =>
                          void write("/api/ingest/batches", {
                            preparation_id: prep.preparation_id,
                            expected_revision: prep.revision,
                            manifest_hash: prep.manifest_hash,
                            ...modeBody(),
                          })
                        }
                      >
                        接受固定清单并开始
                      </button>
                      <button disabled={busy} onClick={() => setConfirm(false)}>
                        返回调整
                      </button>
                    </div>
                  )}
                </>
              )}
              {prep.manifest_hash && (
                <ImportItems
                  path={`/api/ingest/preparations/${prep.preparation_id}/items`}
                  refreshKey={prep.manifest_hash}
                  onError={fail}
                  onOpen={onOpen}
                />
              )}
            </div>
          )}
        </>
      )}
      {sourceStale && (
        <p role="alert">
          已选择的来源上下文已变化。请重新选择并确认，不会自动换源。
        </p>
      )}
      {options?.auto_process_new && (
        <p role="alert">
          自动处理新图已开启，请先在设置中显式关闭；本页不会代为更改。
        </p>
      )}
      {options?.tagging_reason && (
        <p>带标签处理不可用：{options.tagging_reason}。仍可仅导入。</p>
      )}
      <div className="toolbar">
        <button disabled={busy} onClick={() => navigate("tags")}>
          打开新图处理设置
        </button>
        <button disabled={busy} onClick={() => navigate("settings")}>
          打开设置
        </button>
        <button disabled={busy} onClick={() => navigate("sources")}>
          打开来源管理
        </button>
        <button disabled={busy} onClick={() => navigate("library")}>
          返回图库
        </button>
      </div>
    </section>
  );
}
