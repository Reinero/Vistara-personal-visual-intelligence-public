import { useSyncExternalStore } from "react";
let current = 192;
try {
  const saved = Number(localStorage.getItem("pvi.thumbnailSize"));
  if (Number.isFinite(saved) && saved >= 96 && saved <= 512) current = saved;
} catch {
  /* Display preference is optional. */
}
const listeners = new Set<() => void>();
export function useThumbnailSize(): [number, (value: number) => void] {
  const value = useSyncExternalStore(
    (listener) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    () => current,
  );
  return [
    value,
    (next) => {
      current = Math.max(96, Math.min(512, Math.round(next)));
      try {
        localStorage.setItem("pvi.thumbnailSize", String(current));
      } catch {
        /* Continue in memory. */
      }
      for (const notify of listeners) notify();
    },
  ];
}
export function ThumbnailSizeControl({
  value,
  onChange,
}: {
  value: number;
  onChange: (size: number) => void;
}) {
  return (
    <label className="thumbnail-size-control">
      列表预览大小
      <input
        aria-label="列表预览大小"
        type="range"
        min={96}
        max={512}
        step={1}
        value={value}
        onChange={(e) => onChange(Number(e.target.value))}
      />
      <output>{value}px</output>
    </label>
  );
}
