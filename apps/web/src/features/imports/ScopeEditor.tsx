import { useEffect, useRef, useState } from "react";
import { Library, request } from "../../shared/api";
import { Node, Selection, emptySelection, bytes } from "./types";

type Entry = Node & {
  name: string;
  selectable: boolean;
  reason: string | null;
  size?: number;
};
type Listing = { entries: Entry[]; next_cursor: string | null };
export function ScopeEditor({
  libraries,
  libraryId,
  setLibrary,
  value,
  onChange,
  disabled,
  onRegister,
  onError,
}: {
  libraries: Library[];
  libraryId: string;
  setLibrary: (id: string) => void;
  value: Selection;
  onChange: (s: Selection) => void;
  disabled: boolean;
  onRegister: () => void;
  onError: (e: unknown) => void;
}) {
  const [directory, setDirectory] = useState("");
  const [entries, setEntries] = useState<Entry[]>([]),
    [next, setNext] = useState<string | null>(null);
  const [loading, setLoading] = useState(false),
    [error, setError] = useState("");
  const [manual, setManual] = useState(""),
    [manualKind, setManualKind] = useState<"FILE" | "DIRECTORY">("DIRECTORY");
  const sequence = useRef(0),
    scope = useRef("");
  scope.current = `${libraryId}:${directory}`;
  const title = useRef<HTMLHeadingElement>(null);
  const failed = (e: unknown) => {
    setError((e as Error).message);
    onError(e);
  };
  async function browse(cursor: string | null = null) {
    const ticket = ++sequence.current,
      context = scope.current;
    if (!libraryId) return;
    setLoading(true);
    setError("");
    try {
      const result = await request<Listing>(
        `/api/libraries/${libraryId}/browse`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ relative_path: directory, cursor, limit: 50 }),
        },
      );
      if (ticket !== sequence.current || context !== scope.current) return;
      setEntries((old) =>
        cursor ? [...old, ...result.entries] : result.entries,
      );
      setNext(result.next_cursor);
    } catch (e) {
      if (ticket === sequence.current && context === scope.current) {
        setNext(null);
        failed(e);
      }
    } finally {
      if (ticket === sequence.current) setLoading(false);
    }
  }
  useEffect(() => {
    setDirectory("");
  }, [libraryId]);
  useEffect(() => {
    setEntries([]);
    setNext(null);
    setLoading(false);
    if (libraryId) void browse();
    return () => {
      sequence.current++;
    };
  }, [libraryId, directory]);
  function add(node: Node, exclude = false) {
    const key = exclude ? "exclude" : "include";
    if (value[key].some((n) => n.relative_path === node.relative_path)) {
      onChange({
        ...value,
        [key]: value[key].map((n) =>
          n.relative_path === node.relative_path ? node : n,
        ),
      });
      return;
    }
    onChange({ ...value, [key]: [...value[key], node] });
  }
  const covered = (p: string, kind: "FILE" | "DIRECTORY") =>
    value.include.some(
      (n) =>
        n.kind === "DIRECTORY" &&
        n.relative_path !== p &&
        (n.recursive
          ? !n.relative_path || p.startsWith(n.relative_path + "/")
          : kind === "FILE" &&
            p.split("/").slice(0, -1).join("/") === n.relative_path),
    );
  const filters = value.filters;
  function numberFilter(key: "min_bytes" | "max_bytes", raw: string) {
    onChange({
      ...value,
      filters: {
        ...filters,
        [key]: raw === "" && key === "max_bytes" ? null : Number(raw),
      },
    });
  }
  function dateFilter(key: "modified_from" | "modified_before", raw: string) {
    onChange({
      ...value,
      filters: { ...filters, [key]: raw ? new Date(raw).toISOString() : null },
    });
  }
  const localDate = (raw: string | null) => {
    if (!raw) return "";
    const d = new Date(raw);
    return new Date(d.getTime() - d.getTimezoneOffset() * 60000)
      .toISOString()
      .slice(0, 16);
  };
  return (
    <fieldset disabled={disabled} className="scope-editor">
      <legend>选择导入范围</legend>
      <label>
        本地图库
        <select
          aria-label="导入图库"
          value={libraryId}
          onChange={(e) => {
            setDirectory("");
            setLibrary(e.target.value);
          }}
        >
          <option value="">请选择图库</option>
          {libraries
            .filter((l) => l.enabled)
            .map((l) => (
              <option key={l.library_id} value={l.library_id}>
                {l.display_name}
              </option>
            ))}
        </select>
      </label>
      <button type="button" onClick={onRegister}>
        登记新目录
      </button>
      <p>只登记原路径，不移动或修改原图。未保存的选择草稿在刷新后丢失。</p>
      {libraryId && (
        <>
          <h3 ref={title} tabIndex={-1}>
            目录：{directory || "图库根目录"}
          </h3>
          <div className="toolbar">
            <button
              type="button"
              disabled={!directory}
              onClick={() =>
                setDirectory(directory.split("/").slice(0, -1).join("/"))
              }
            >
              上一级
            </button>
            <button
              type="button"
              disabled={loading}
              onClick={() => void browse()}
            >
              刷新目录
            </button>
            <button
              type="button"
              onClick={() =>
                add({
                  relative_path: directory,
                  kind: "DIRECTORY",
                  recursive: false,
                })
              }
            >
              选择当前目录（仅此层）
            </button>
            <button
              type="button"
              onClick={() =>
                add({
                  relative_path: directory,
                  kind: "DIRECTORY",
                  recursive: true,
                })
              }
            >
              选择当前目录（包含子目录）
            </button>
            <button
              type="button"
              onClick={() =>
                add({ relative_path: directory, kind: "DIRECTORY" }, true)
              }
            >
              排除当前目录
            </button>
          </div>
          {loading && <p role="status">正在读取目录…</p>}
          {error && (
            <p role="alert">
              目录未完整读取：{error}。可重试或指定根内相对路径进行异步预检。
            </p>
          )}
          {!loading && !error && !entries.length && <p>此层没有文件或目录。</p>}
          <ul className="scope-entries">
            {entries.map((e) => (
              <li key={e.relative_path}>
                <label>
                  <input
                    type="checkbox"
                    aria-label={`选择 ${e.name}`}
                    disabled={!e.selectable || covered(e.relative_path, e.kind)}
                    checked={
                      value.include.some(
                        (n) => n.relative_path === e.relative_path,
                      ) || covered(e.relative_path, e.kind)
                    }
                    onChange={(event) =>
                      event.target.checked
                        ? add({
                            relative_path: e.relative_path,
                            kind: e.kind,
                            recursive: false,
                          })
                        : onChange({
                            ...value,
                            include: value.include.filter(
                              (n) => n.relative_path !== e.relative_path,
                            ),
                          })
                    }
                  />
                  {e.name}
                </label>
                {e.kind === "DIRECTORY" && (
                  <button
                    type="button"
                    disabled={!e.selectable}
                    onClick={() => {
                      setDirectory(e.relative_path);
                      requestAnimationFrame(() => title.current?.focus());
                    }}
                  >
                    打开 {e.name}
                  </button>
                )}
                <span className="muted">
                  {e.reason ||
                    (covered(e.relative_path, e.kind)
                      ? "由父目录覆盖"
                      : e.kind === "DIRECTORY"
                        ? "目录"
                        : bytes(e.size || 0))}
                </span>
                <button
                  type="button"
                  disabled={!e.selectable}
                  onClick={() =>
                    add({ relative_path: e.relative_path, kind: e.kind }, true)
                  }
                >
                  排除 {e.name}
                </button>
              </li>
            ))}
          </ul>
          {next && (
            <button
              type="button"
              disabled={loading}
              onClick={() => void browse(next)}
            >
              更多目录项
            </button>
          )}
          <div className="toolbar">
            <label>
              根内相对路径
              <input
                value={manual}
                onChange={(e) => setManual(e.target.value)}
                placeholder="例如 pictures/scene.png"
              />
            </label>
            <label>
              路径类型
              <select
                value={manualKind}
                onChange={(e) =>
                  setManualKind(e.target.value as "FILE" | "DIRECTORY")
                }
              >
                <option value="DIRECTORY">目录（仅此层）</option>
                <option value="FILE">文件</option>
              </select>
            </label>
            <button
              type="button"
              disabled={!manual.trim()}
              onClick={() => {
                add({
                  relative_path: manual,
                  kind: manualKind,
                  recursive: false,
                });
                setManual("");
              }}
            >
              添加相对路径
            </button>
          </div>
        </>
      )}
      <h3>已选范围（包含与排除）</h3>
      {(["include", "exclude"] as const).map((key) => (
        <ul key={key}>
          {value[key].map((n) => (
            <li key={n.relative_path}>
              <span>
                {key === "include" ? "包含" : "排除"}：
                {n.relative_path || "图库根目录"}
              </span>
              {key === "include" && n.kind === "DIRECTORY" && (
                <label>
                  <input
                    type="checkbox"
                    checked={Boolean(n.recursive)}
                    onChange={(e) =>
                      onChange({
                        ...value,
                        include: value.include.map((v) =>
                          v === n ? { ...v, recursive: e.target.checked } : v,
                        ),
                      })
                    }
                  />
                  包含子目录
                </label>
              )}
              <button
                type="button"
                onClick={() => {
                  onChange({
                    ...value,
                    [key]: value[key].filter((v) => v !== n),
                  });
                  title.current?.focus();
                }}
              >
                移除{key === "include" ? "包含" : "排除"}{" "}
                {n.relative_path || "根目录"}
              </button>
            </li>
          ))}
        </ul>
      ))}
      <h3>候选筛选（字段之间 AND）</h3>
      <div className="toolbar">
        {["jpg", "jpeg", "png", "webp"].map((ext) => (
          <label key={ext}>
            <input
              type="checkbox"
              checked={filters.extensions.includes(ext)}
              onChange={(e) =>
                onChange({
                  ...value,
                  filters: {
                    ...filters,
                    extensions: e.target.checked
                      ? [...filters.extensions, ext].sort()
                      : filters.extensions.filter((x) => x !== ext),
                  },
                })
              }
            />
            {ext}
          </label>
        ))}
      </div>
      <p>格式内部 OR；不支持视频/动画/多页。解码和像素限制在入库时再次核验。</p>
      <div className="scope-fields">
        <label>
          最小文件字节
          <input
            type="number"
            min="0"
            step="1"
            value={filters.min_bytes}
            onChange={(e) => numberFilter("min_bytes", e.target.value)}
          />
        </label>
        <label>
          最大文件字节（留空沿用安全上限）
          <input
            type="number"
            min="0"
            step="1"
            value={filters.max_bytes ?? ""}
            onChange={(e) => numberFilter("max_bytes", e.target.value)}
          />
        </label>
        <label>
          修改时间从
          <input
            type="datetime-local"
            value={localDate(filters.modified_from)}
            onChange={(e) => dateFilter("modified_from", e.target.value)}
          />
        </label>
        <label>
          修改时间早于
          <input
            type="datetime-local"
            value={localDate(filters.modified_before)}
            onChange={(e) => dateFilter("modified_before", e.target.value)}
          />
        </label>
      </div>
      <p>按本地时区输入，指文件修改时间而非创作时间。</p>
      <button
        type="button"
        onClick={() =>
          onChange({ ...value, filters: emptySelection().filters })
        }
      >
        清空筛选
      </button>
    </fieldset>
  );
}
