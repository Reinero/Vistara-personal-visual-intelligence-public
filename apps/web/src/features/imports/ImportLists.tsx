import { useEffect, useRef, useState } from "react";
import { Asset, Library, request } from "../../shared/api";
import { PrivateImage } from "../../shared/PrivateImage";
import { Batch, Item, Page, label, bytes } from "./types";
import { recoveryAdvice } from "./recovery";

export function ImportItems({
  path,
  refreshKey,
  onError,
  onOpen,
}: {
  path: string;
  refreshKey: string;
  onError: (e: unknown) => void;
  onOpen: (a: Asset) => void;
}) {
  const [rows, setRows] = useState<Item[]>([]),
    [next, setNext] = useState<string | null>(null),
    [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  const ticket = useRef(0),
    context = useRef(path);
  context.current = path;
  async function load(cursor: string | null = null) {
    const own = ++ticket.current,
      key = path;
    setBusy(true);
    setError("");
    try {
      const page = await request<Page<Item>>(
        `${path}${path.includes("?") ? "&" : "?"}limit=30${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
      );
      if (own !== ticket.current || key !== context.current) return;
      setRows((old) => (cursor ? [...old, ...page.items] : page.items));
      setNext(page.next_cursor);
    } catch (e) {
      if (own === ticket.current && key === context.current) {
        setError((e as Error).message);
        setNext(null);
        onError(e);
      }
    } finally {
      if (own === ticket.current) setBusy(false);
    }
  }
  useEffect(() => {
    setRows([]);
    setNext(null);
    void load();
    return () => {
      ticket.current++;
    };
  }, [path, refreshKey]);
  const openTicket = useRef(0);
  useEffect(
    () => () => {
      openTicket.current++;
    },
    [path],
  );
  async function open(id: string) {
    const own = ++openTicket.current;
    try {
      const asset = await request<Asset>(`/api/assets/${id}`);
      if (own === openTicket.current) onOpen(asset);
    } catch (e) {
      if (own === openTicket.current) onError(e);
    }
  }
  return (
    <div className="import-items">
      <button disabled={busy} onClick={() => void load()}>
        刷新项目列表
      </button>
      {error && (
        <p role="alert">
          项目读取失败：{error}，请刷新；旧内容不代表最新状态。
        </p>
      )}
      {busy && <p role="status">正在读取项目…</p>}
      {!busy && !error && !rows.length && <p>当前条件没有项目。</p>}
      <ul>
        {rows.map((row, index) => (
          <li key={row.relative_path || row.asset_id || index}>
            {row.relative_path ? (
              <>
                <strong>{row.relative_path}</strong>
                <span>
                  {label(row.state || "")}{" "}
                  {row.size !== undefined && bytes(row.size)}
                </span>
                {row.error_code && (
                  <>
                    <code>{row.error_code}</code>
                    <p>{recoveryAdvice(row.error_code)}</p>
                  </>
                )}
              </>
            ) : (
              row.asset_id && (
                <button
                  data-asset-id={row.asset_id}
                  onClick={() => void open(row.asset_id!)}
                >
                  <PrivateImage assetId={row.asset_id} alt="本批成功图片" />
                  <span>查看图片 {index + 1}</span>
                </button>
              )
            )}
          </li>
        ))}
      </ul>
      {next && (
        <button disabled={busy} onClick={() => void load(next)}>
          加载更多项目
        </button>
      )}
    </div>
  );
}

export function ImportHistory({
  libraries,
  onNavigate,
  onError,
}: {
  libraries: Library[];
  onNavigate: (p: string) => void;
  onError: (e: unknown) => void;
}) {
  const [library, setLibrary] = useState(""),
    [state, setState] = useState("");
  const [rows, setRows] = useState<Batch[]>([]),
    [next, setNext] = useState<string | null>(null),
    [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  const ticket = useRef(0),
    context = useRef("");
  context.current = `${library}:${state}`;
  async function load(cursor: string | null = null) {
    const own = ++ticket.current,
      key = context.current;
    setBusy(true);
    setError("");
    try {
      const p = await request<Page<Batch>>(
        `/api/ingest/batches?limit=20${library ? `&library_id=${encodeURIComponent(library)}` : ""}${state ? `&state=${state}` : ""}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
      );
      if (own !== ticket.current || key !== context.current) return;
      setRows((old) => (cursor ? [...old, ...p.items] : p.items));
      setNext(p.next_cursor);
    } catch (e) {
      if (own === ticket.current && key === context.current) {
        setError((e as Error).message);
        setNext(null);
        onError(e);
      }
    } finally {
      if (own === ticket.current) setBusy(false);
    }
  }
  useEffect(() => {
    setRows([]);
    setNext(null);
    void load();
    return () => {
      ticket.current++;
    };
  }, [library, state]);
  return (
    <div className="panel">
      <h3>导入批次历史</h3>
      <div className="toolbar">
        <label>
          历史图库
          <select value={library} onChange={(e) => setLibrary(e.target.value)}>
            <option value="">全部已登记图库</option>
            {libraries.map((l) => (
              <option key={l.library_id} value={l.library_id}>
                {l.display_name}
              </option>
            ))}
          </select>
        </label>
        <label>
          批次状态
          <select value={state} onChange={(e) => setState(e.target.value)}>
            <option value="">全部</option>
            {[
              "QUEUED",
              "RUNNING",
              "SUCCEEDED",
              "PARTIAL",
              "FAILED",
              "CANCELLED",
            ].map((s) => (
              <option key={s} value={s}>
                {label(s)}
              </option>
            ))}
          </select>
        </label>
        <button disabled={busy} onClick={() => void load()}>
          刷新批次历史
        </button>
      </div>
      {error && <p role="alert">历史读取失败：{error}</p>}
      {busy && <p role="status">正在读取历史…</p>}
      {!busy && !error && !rows.length && <p>没有符合条件的批次。</p>}
      <ul>
        {rows.map((b) => (
          <li key={b.batch_id}>
            <button onClick={() => onNavigate(`imports/${b.batch_id}`)}>
              {libraries.find((l) => l.library_id === b.library_id)
                ?.display_name || "已登记图库"}{" "}
              · {b.batch_id.slice(0, 8)} · {label(b.state)}
            </button>
            <span>
              入库 {b.counts.succeeded}/{b.counts.total_paths} 路径 ·{" "}
              {label(b.publication_state)}
            </span>
          </li>
        ))}
      </ul>
      {next && (
        <button disabled={busy} onClick={() => void load(next)}>
          更多历史批次
        </button>
      )}
    </div>
  );
}
