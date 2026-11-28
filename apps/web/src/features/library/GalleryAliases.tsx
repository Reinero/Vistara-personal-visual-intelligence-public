import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import {
  APIError,
  getSessionRevision,
  mutate,
  request,
  resolvePending,
} from "../../shared/api";
import type { GalleryConcept } from "./GalleryTagSearch";

const path = "/api/tags/user-aliases";
const box = "pvi.gallery.alias.intent";
const json = { "Content-Type": "application/json" };

type Concept = GalleryConcept & { aliases: string[] };
type Context = {
  store_id: string;
  revision: number;
  taxonomy_revision: number;
};
type Row = {
  alias_id: string;
  alias: string;
  concept_id: string;
  created_revision: number;
  retracted_revision: number | null;
};
type Page = Context & { items: Row[]; next_cursor: string | null };
type Resolution = Context & { matches: { concept: Concept }[] };
type Preview = Resolution & {
  alias: string;
  concept: Concept;
  can_add: boolean;
};
type Receipt = Context & { record: Row };
type Write = {
  concept: Concept;
  storeId: string;
  alias: string;
  retractId?: string;
  createdRevision?: number;
  body: {
    expected_revision: number;
    expected_taxonomy_revision: number;
    alias?: string;
    concept_id?: string;
  };
};
type Intent = Write & { key: string };

function writePath(write: Write) {
  return write.retractId
    ? `${path}/${encodeURIComponent(write.retractId)}/retract`
    : path;
}

export function pendingGalleryAlias(): Intent | null {
  try {
    const intent: Intent | null = JSON.parse(
      sessionStorage.getItem(box) || "null",
    );
    const shared = JSON.parse(sessionStorage.getItem("pvi.pending") || "null");
    return intent &&
      typeof intent.key === "string" &&
      shared?.method === "POST" &&
      shared.path === writePath(intent) &&
      shared.idempotency_key === intent.key
      ? intent
      : null;
  } catch {
    return null;
  }
}

function clearIntent(key: string | undefined) {
  try {
    if (key && JSON.parse(sessionStorage.getItem(box) || "null")?.key === key)
      sessionStorage.removeItem(box);
  } catch {
    // Leave recovery data the current request cannot identify.
  }
}

function revisions(context: Context) {
  return {
    expected_revision: context.revision,
    expected_taxonomy_revision: context.taxonomy_revision,
  };
}

function preventComposingEnter(event: KeyboardEvent<HTMLInputElement>) {
  if (
    event.key === "Enter" &&
    (event.nativeEvent.isComposing || event.keyCode === 229)
  )
    event.preventDefault();
}

function verifyReceipt(receipt: Receipt, write: Write) {
  const row = receipt?.record;
  const revision = write.body.expected_revision + 1;
  if (
    receipt?.store_id !== write.storeId ||
    receipt.revision !== revision ||
    receipt.taxonomy_revision !== write.body.expected_taxonomy_revision ||
    row?.concept_id !== write.concept.concept_id ||
    row.alias !== write.alias ||
    typeof row.alias_id !== "string" ||
    !row.alias_id ||
    (write.retractId
      ? row.alias_id !== write.retractId ||
        row.retracted_revision !== revision ||
        row.created_revision !== write.createdRevision
      : row.retracted_revision !== null || row.created_revision !== revision)
  ) {
    throw new APIError("ALIAS_RECEIPT_MISMATCH", "别名回执与提交内容不一致");
  }
}

export function GalleryAliases({
  initialName,
  onSaved,
  onError,
  onClose,
}: {
  initialName: string;
  onSaved: (revision: number) => void;
  onError: (error: unknown) => void;
  onClose: () => void;
}) {
  const [pending, setPending] = useState(pendingGalleryAlias);
  const [name, setName] = useState(initialName);
  const [concept, setConcept] = useState<Concept | null>(
    pending?.concept ?? null,
  );
  const [choices, setChoices] = useState<Concept[]>([]);
  const [page, setPage] = useState<Page | null>(null);
  const [input, setInput] = useState("");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [retract, setRetract] = useState<Row | null>(null);
  const [message, setMessage] = useState("");
  const [problem, setProblem] = useState("");
  const [busy, setBusy] = useState(false);
  const lock = useRef(false);
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  function report(error: unknown) {
    if (error instanceof APIError) {
      if (error.code === "STALE_SESSION") return;
      if (error.status === 401) onError(error);
      const labels: Record<string, string> = {
        ALIAS_CONTEXT_CHANGED:
          "别名或词表已更新。请刷新别名后重新预览或选择撤销记录。",
        ALIAS_CONFLICT: "该词已被登记。请重新预览查看占用它的概念。",
        ALIAS_ALREADY_RETRACTED: "该别名已撤销，请刷新别名列表。",
        CURSOR_STALE: "别名列表已更新，请从第一页重新读取。",
      };
      setProblem(labels[error.code] || error.message);
    } else setProblem("操作失败，请重试。");
  }

  async function act(work: (current: () => boolean) => Promise<void>) {
    if (lock.current) return;
    const epoch = getSessionRevision();
    const current = () => mounted.current && epoch === getSessionRevision();
    lock.current = true;
    setBusy(true);
    setProblem("");
    try {
      await work(current);
    } catch (error) {
      if (current()) report(error);
    } finally {
      lock.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  async function readAliases(target: Concept, cursor?: string) {
    const query = new URLSearchParams({
      concept_id: target.concept_id,
      limit: "50",
    });
    if (cursor) query.set("cursor", cursor);
    const result = await request<Page>(`${path}?${query}`);
    if (
      result.items.some(
        (row) =>
          row.concept_id !== target.concept_id ||
          row.retracted_revision !== null,
      )
    )
      throw new APIError(
        "ALIAS_LIST_MISMATCH",
        "别名列表与所选概念不一致，请重试",
      );
    return result;
  }

  async function select(target: Concept, current: () => boolean) {
    setConcept(target);
    setPage(null);
    setChoices([]);
    const loaded = await readAliases(target);
    if (current()) setPage(loaded);
  }

  function lookup() {
    void act(async (current) => {
      setMessage("");
      setChoices([]);
      setConcept(null);
      setPage(null);
      setPreview(null);
      setRetract(null);
      const query = new URLSearchParams({
        alias: name.trim().normalize("NFC"),
      });
      const result = await request<Resolution>(
        `/api/tags/resolve-name?${query}`,
      );
      if (!current()) return;
      const candidates = [
        ...new Map(
          result.matches.map(({ concept }) => [concept.concept_id, concept]),
        ).values(),
      ];
      if (candidates.length === 1) await select(candidates[0], current);
      else if (candidates.length) setChoices(candidates);
      else setMessage("未找到已登记的目标概念。");
    });
  }

  function refresh() {
    if (!concept) return;
    void act(async (current) => {
      setPreview(null);
      setRetract(null);
      setPage(null);
      const loaded = await readAliases(concept);
      if (current()) setPage(loaded);
    });
  }

  function more() {
    if (!concept || !page?.next_cursor) return;
    void act(async (current) => {
      const loaded = await readAliases(concept, page.next_cursor!);
      if (!current()) return;
      if (
        loaded.store_id !== page.store_id ||
        loaded.revision !== page.revision ||
        loaded.taxonomy_revision !== page.taxonomy_revision
      ) {
        setPage(null);
        setRetract(null);
        setPreview(null);
        throw new APIError("CURSOR_STALE", "别名列表已更新");
      }
      setPage({ ...loaded, items: [...page.items, ...loaded.items] });
    });
  }

  function previewAdd() {
    if (!concept) return;
    void act(async (current) => {
      setMessage("");
      setPreview(null);
      setRetract(null);
      const candidate = await request<Preview>(`${path}/preview`, {
        method: "POST",
        headers: json,
        body: JSON.stringify({
          alias: input.trim().normalize("NFC"),
          concept_id: concept.concept_id,
        }),
      });
      if (!current()) return;
      if (
        candidate.concept.concept_id !== concept.concept_id ||
        candidate.store_id !== page?.store_id
      )
        throw new APIError("ALIAS_CONTEXT_CHANGED", "预览与当前图库不一致");
      setPreview(candidate);
    });
  }

  async function finish(write: Write, current: () => boolean, epoch: number) {
    if (epoch === getSessionRevision())
      onSaved(write.body.expected_revision + 1);
    if (!current()) return;
    setPending(null);
    setPreview(null);
    setRetract(null);
    setPage(null);
    setInput("");
    setConcept(write.concept);
    setMessage(
      write.retractId ? "已撤销所选别名。" : "别名已保存，可以搜图了。",
    );
    const loaded = await readAliases(write.concept);
    if (current()) setPage(loaded);
  }

  async function writeAlias(
    write: Write,
    current: () => boolean,
    replayKey?: string,
  ) {
    const epoch = getSessionRevision();
    let key = replayKey;
    try {
      await mutate<Receipt>(
        writePath(write),
        write.body,
        (receipt) => verifyReceipt(receipt, write),
        (identity) => {
          key = identity.idempotency_key;
          sessionStorage.setItem(
            box,
            JSON.stringify({ ...write, key: identity.idempotency_key }),
          );
        },
        replayKey
          ? {
              key: replayKey,
              confirmedRejection: (error) =>
                [
                  "ALIAS_CONTEXT_CHANGED",
                  "ALIAS_CONFLICT",
                  "ALIAS_ALREADY_RETRACTED",
                  "ALIAS_NOT_FOUND",
                ].includes(error.code),
            }
          : undefined,
      );
    } catch (error) {
      if (current()) {
        setPending(pendingGalleryAlias());
        setPreview(null);
        setRetract(null);
        if (!pendingGalleryAlias()) clearIntent(key);
      }
      throw error;
    }
    clearIntent(key);
    await finish(write, current, epoch);
  }

  function submit(write: Write) {
    if (sessionStorage.getItem("pvi.pending")) {
      setProblem("请先查证上一次修改，再提交新操作。");
      return;
    }
    void act(async (current) => {
      setMessage("");
      await writeAlias(write, current);
    });
  }

  function recover(retry: boolean) {
    const intent = pendingGalleryAlias();
    if (!intent) {
      setPending(null);
      setMessage("这条待确认记录已处理。请核对最新别名列表。");
      refresh();
      return;
    }
    void act(async (current) => {
      const context = await readAliases(intent.concept);
      if (!current()) return;
      if (context.store_id !== intent.storeId)
        throw new APIError("ALIAS_WRONG_STORE", "请连接原图库查证该操作。");
      if (retry) await writeAlias(intent, current, intent.key);
      else {
        const epoch = getSessionRevision();
        const result = await resolvePending<Receipt>(
          (receipt) => verifyReceipt(receipt, intent),
          intent.key,
        );
        if (result.state === "FOUND") {
          clearIntent(intent.key);
          await finish(intent, current, epoch);
        } else if (current()) setMessage("尚未查到回执。可以用原请求重试。");
      }
    });
  }

  const disabled = busy || Boolean(pending);
  return (
    <section className="panel" aria-label="图库别名管理">
      <div className="toolbar">
        <h3>管理标签别名</h3>
        <button disabled={busy} onClick={onClose}>
          关闭别名管理
        </button>
      </div>
      {message && <p role="status">{message}</p>}
      {problem && <p role="alert">{problem}</p>}
      {pending && (
        <div className="toolbar">
          <span>别名操作结果待确认。</span>
          <button disabled={busy} onClick={() => recover(false)}>
            查证别名操作
          </button>
          <button disabled={busy} onClick={() => recover(true)}>
            用原请求重试
          </button>
        </div>
      )}
      <form
        className="toolbar gallery-tag-search"
        onSubmit={(e) => {
          e.preventDefault();
          if (!disabled && name.trim()) lookup();
        }}
      >
        <label>
          目标概念{" "}
          <input
            value={name}
            disabled={disabled}
            onKeyDown={preventComposingEnter}
            onChange={(e) => {
              setName(e.target.value);
              setConcept(null);
              setPage(null);
              setPreview(null);
              setRetract(null);
              setChoices([]);
            }}
          />
        </label>
        <button
          disabled={disabled || !name.trim() || [...name.trim()].length > 512}
        >
          查找概念
        </button>
      </form>
      {choices.length > 0 && (
        <div className="toolbar gallery-tag-search" aria-label="目标概念候选">
          <span>有多个同名概念，请选择。</span>
          {choices.map((candidate) => (
            <button
              key={candidate.concept_id}
              disabled={disabled}
              onClick={() => void act((current) => select(candidate, current))}
            >
              {candidate.display_name} ({candidate.slug})
            </button>
          ))}
        </div>
      )}
      {concept && (
        <>
          <p>
            <strong>{concept.display_name}</strong> ({concept.slug})
          </p>
          <p>词表内置别名：{concept.aliases.join("、") || "无"}</p>
          <div className="toolbar">
            <strong>用户别名</strong>
            <button disabled={disabled} onClick={refresh}>
              刷新别名
            </button>
          </div>
          {page &&
            (page.items.length ? (
              <ul>
                {page.items.map((row) => (
                  <li key={row.alias_id}>
                    <span>{row.alias}</span>{" "}
                    <button
                      disabled={disabled}
                      aria-label={`撤销别名 ${row.alias}`}
                      onClick={() => {
                        setMessage("");
                        setPreview(null);
                        setRetract(row);
                      }}
                    >
                      撤销
                    </button>
                  </li>
                ))}
              </ul>
            ) : (
              <p>暂无用户别名。</p>
            ))}
          {page?.next_cursor && (
            <button disabled={disabled} onClick={more}>
              更多用户别名
            </button>
          )}
          {page && retract && (
            <div className="toolbar" aria-label="确认撤销别名">
              <span>
                撤销「{retract.alias}」与「{concept.display_name}」的关联？
              </span>
              <button
                disabled={disabled}
                onClick={() =>
                  submit({
                    concept,
                    storeId: page.store_id,
                    alias: retract.alias,
                    retractId: retract.alias_id,
                    createdRevision: retract.created_revision,
                    body: revisions(page),
                  })
                }
              >
                确认撤销
              </button>
              <button disabled={disabled} onClick={() => setRetract(null)}>
                取消撤销
              </button>
            </div>
          )}
          <form
            className="toolbar gallery-tag-search"
            onSubmit={(e) => {
              e.preventDefault();
              if (
                !disabled &&
                page &&
                input.trim() &&
                [...input.trim()].length <= 512
              )
                previewAdd();
            }}
          >
            <label>
              新别名{" "}
              <input
                disabled={disabled || !page}
                value={input}
                onKeyDown={preventComposingEnter}
                onChange={(e) => {
                  setInput(e.target.value);
                  setPreview(null);
                }}
              />
            </label>
            <button
              disabled={
                disabled ||
                !page ||
                !input.trim() ||
                [...input.trim()].length > 512
              }
            >
              预览别名
            </button>
          </form>
          {preview && (
            <div aria-label="别名预览">
              <p>
                将「{preview.alias}」关联到「{preview.concept.display_name}」(
                {preview.concept.slug})。
              </p>
              {preview.can_add ? (
                <button
                  disabled={disabled}
                  onClick={() =>
                    submit({
                      concept,
                      storeId: preview.store_id,
                      alias: preview.alias,
                      body: {
                        ...revisions(preview),
                        alias: preview.alias,
                        concept_id: concept.concept_id,
                      },
                    })
                  }
                >
                  保存别名
                </button>
              ) : (
                <p role="alert">
                  该词已被登记：
                  {preview.matches
                    .map(
                      ({ concept: match }) =>
                        `${match.display_name} (${match.slug})`,
                    )
                    .join("、")}
                  。
                </p>
              )}
            </div>
          )}
        </>
      )}
    </section>
  );
}
