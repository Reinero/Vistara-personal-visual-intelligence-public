import { useRef, useState } from "react";
import { Library } from "./api";

export function LibraryScope({
  libraries,
  value,
  onApply,
  label,
}: {
  libraries: Library[];
  value: string[];
  onApply: (ids: string[]) => void;
  label: string;
}) {
  const [open, setOpen] = useState(false);
  const [all, setAll] = useState(true);
  const [draft, setDraft] = useState<string[]>([]);
  const trigger = useRef<HTMLButtonElement>(null);
  const enabled = libraries.filter((l) => l.enabled);
  const valid =
    all ||
    (draft.length > 0 &&
      draft.every((id) => enabled.some((l) => l.library_id === id)));
  function close() {
    setOpen(false);
    trigger.current?.focus();
  }
  return (
    <div
      className="library-scope"
      onKeyDown={(e) => {
        if (open && e.key === "Enter" && e.target instanceof HTMLInputElement) {
          e.preventDefault();
          e.stopPropagation();
        }
        if (e.key === "Escape" && open) {
          e.preventDefault();
          e.stopPropagation();
          close();
        }
      }}
    >
      <button
        type="button"
        ref={trigger}
        aria-expanded={open}
        aria-label={label}
        onClick={() => {
          if (open) close();
          else {
            setAll(value.length === 0);
            setDraft(value);
            setOpen(true);
          }
        }}
      >
        {label} · {value.length ? `已选 ${value.length} 个` : "全部启用图库"}
      </button>
      {open && (
        <fieldset className="scope-options">
          <legend>{label}（勾选后应用）</legend>
          <label>
            <input
              type="checkbox"
              checked={all}
              onChange={(e) => setAll(e.target.checked)}
            />
            全部启用图库
          </label>
          {libraries
            .filter((l) => l.enabled || draft.includes(l.library_id))
            .map((l) => (
              <label key={l.library_id}>
                <input
                  type="checkbox"
                  checked={!all && draft.includes(l.library_id)}
                  onChange={(e) => {
                    setAll(false);
                    setDraft((old) =>
                      e.target.checked
                        ? [...new Set([...(all ? [] : old), l.library_id])]
                        : old.filter((id) => id !== l.library_id),
                    );
                  }}
                />
                {l.display_name}
                {!l.enabled && "（已停用，请取消勾选）"}
              </label>
            ))}
          {!valid && (
            <p role="status">
              请选择至少一个可用图库，或明确选择全部启用图库。
            </p>
          )}
          <div className="toolbar">
            <button
              type="button"
              disabled={!valid}
              onClick={() => {
                onApply(all ? [] : draft);
                close();
              }}
            >
              应用筛选
            </button>
            <button type="button" onClick={close}>
              取消筛选
            </button>
          </div>
        </fieldset>
      )}
    </div>
  );
}
