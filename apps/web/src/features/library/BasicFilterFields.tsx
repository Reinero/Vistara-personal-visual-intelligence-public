import type { Library } from "../../shared/api";
import type { Query } from "./BrowsePage";

export function BasicFilterFields({
  draft,
  setDraft,
  libraries,
  showLibrary = true,
}: {
  draft: Query;
  setDraft: (q: Query) => void;
  libraries: Library[];
  showLibrary?: boolean;
}) {
  const localTime = (value: string | null) => {
    if (!value) return "";
    const date = new Date(value);
    return new Date(date.getTime() - date.getTimezoneOffset() * 60000)
      .toISOString()
      .slice(0, 16);
  };
  return (
    <>
      <div className="browse-fields">
        {showLibrary && (
          <label>
            浏览图库
            <select
              aria-label="浏览图库"
              value={draft.library_ids[0] || ""}
              onChange={(e) =>
                setDraft({
                  ...draft,
                  library_ids: e.target.value ? [e.target.value] : [],
                  directory: null,
                })
              }
            >
              <option value="">全部启用图库</option>
              {libraries
                .filter((l) => l.enabled)
                .map((l) => (
                  <option key={l.library_id} value={l.library_id}>
                    {l.display_name}
                  </option>
                ))}
            </select>
          </label>
        )}
        <label>
          文件名或路径包含
          <input
            value={draft.path_text}
            onChange={(e) => setDraft({ ...draft, path_text: e.target.value })}
          />
        </label>
        <label>
          收藏筛选
          <select
            aria-label="收藏筛选"
            value={draft.favorite === null ? "all" : String(draft.favorite)}
            onChange={(e) =>
              setDraft({
                ...draft,
                favorite:
                  e.target.value === "all" ? null : e.target.value === "true",
              })
            }
          >
            <option value="all">全部</option>
            <option value="true">仅收藏</option>
            <option value="false">未收藏</option>
          </select>
        </label>
        <label>
          排序
          <select
            aria-label="浏览排序"
            value={draft.sort}
            onChange={(e) => setDraft({ ...draft, sort: e.target.value })}
          >
            {[
              ["name", "名称"],
              ["imported", "导入时间"],
              ["modified", "修改时间"],
              ["bytes", "字节"],
              ["area", "像素面积"],
            ].flatMap(([v, n]) =>
              ["asc", "desc"].map((d) => (
                <option key={v + d} value={`${v}_${d}`}>
                  {n} · {d === "asc" ? "升序" : "降序"}
                </option>
              )),
            )}
          </select>
        </label>
        {(
          [
            ["min_bytes", "最小字节"],
            ["max_bytes", "最大字节"],
            ["min_width", "最小宽度"],
            ["max_width", "最大宽度"],
            ["min_height", "最小高度"],
            ["max_height", "最大高度"],
          ] as const
        ).map(([key, name]) => (
          <label key={key}>
            {name}
            <input
              type="number"
              min="0"
              step="1"
              value={draft[key] ?? ""}
              onChange={(e) =>
                setDraft({
                  ...draft,
                  [key]: e.target.value === "" ? null : Number(e.target.value),
                })
              }
            />
          </label>
        ))}
        {(
          [
            ["modified_from", "修改时间从"],
            ["modified_before", "修改时间早于"],
          ] as const
        ).map(([key, name]) => (
          <label key={key}>
            {name}
            <input
              type="datetime-local"
              value={localTime(draft[key])}
              onChange={(e) =>
                setDraft({
                  ...draft,
                  [key]: e.target.value
                    ? new Date(e.target.value).toISOString()
                    : null,
                })
              }
            />
          </label>
        ))}
      </div>
      <fieldset>
        <legend>格式（不选为全部，内部OR）</legend>
        {["JPEG", "PNG", "WEBP"].map((fmt) => (
          <label key={fmt}>
            <input
              type="checkbox"
              checked={draft.formats.includes(fmt)}
              onChange={(e) =>
                setDraft({
                  ...draft,
                  formats: e.target.checked
                    ? [...draft.formats, fmt]
                    : draft.formats.filter((v) => v !== fmt),
                })
              }
            />
            {fmt}
          </label>
        ))}
      </fieldset>
    </>
  );
}
