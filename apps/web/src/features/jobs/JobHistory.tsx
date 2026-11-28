import { useEffect, useRef, useState } from "react";
import { Job, request } from "../../shared/api";
import { JobList } from "./JobList";
type Page = { items: Job[]; next_cursor: string | null };
export function JobHistory({
  busy,
  onCancel,
  onRetry,
  onError,
}: {
  busy: boolean;
  onCancel: (id: string) => void;
  onRetry: (id: string) => void;
  onError: (error: unknown) => void;
}) {
  const [jobs, setJobs] = useState<Job[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const pages = useRef(1),
    reading = useRef(false),
    alive = useRef(true);
  const oldest = useRef<string | null>(null);
  const failedPage = useRef<string | null | undefined>(undefined);
  const controller = useRef<AbortController | null>(null);
  const errorHandler = useRef(onError);
  errorHandler.current = onError;
  async function load(after: string | null = null) {
    if (reading.current) return;
    reading.current = true;
    const abort = new AbortController();
    controller.current = abort;
    setLoading(true);
    try {
      let next = after;
      const rows: Job[] = [];
      let count = 0;
      for (
        let i = 0;
        i < (after ? 1 : pages.current) ||
        (!after &&
          oldest.current !== null &&
          !rows.some((j) => j.job_id === oldest.current));
        i++
      ) {
        const data: Page = await request(
          `/api/jobs?limit=20${next ? `&cursor=${encodeURIComponent(next)}` : ""}`,
          { signal: abort.signal },
        );
        if (!alive.current || abort.signal.aborted) return;
        count++;
        rows.push(...data.items);
        next = data.next_cursor;
        if (!next) break;
      }
      if (!alive.current) return;
      setJobs((old) => [
        ...new Map(
          (after ? [...old, ...rows] : rows).map((j) => [j.job_id, j]),
        ).values(),
      ]);
      setCursor(next);
      setError("");
      failedPage.current = undefined;
      oldest.current = rows.at(-1)?.job_id || null;
      pages.current = after ? pages.current + 1 : count;
    } catch (e) {
      if (alive.current && !abort.signal.aborted) {
        failedPage.current = after;
        setError((e as Error).message);
        errorHandler.current(e);
      }
    } finally {
      reading.current = false;
      if (alive.current) setLoading(false);
    }
  }
  useEffect(() => {
    alive.current = true;
    void load();
    const timer = setInterval(() => {
      if (failedPage.current === undefined) void load();
    }, 3000);
    return () => {
      alive.current = false;
      controller.current?.abort();
      clearInterval(timer);
    };
  }, []);
  return (
    <section aria-label="任务历史" aria-busy={loading}>
      {error && <p role="alert">任务读取失败，已显示的历史仍保留：{error}</p>}
      <JobList
        jobs={jobs}
        busy={busy}
        onRefresh={() => void load()}
        onCancel={onCancel}
        onRetry={onRetry}
      />
      <p role="status">
        已显示 {jobs.length} 个任务{loading ? " · 正在读取…" : ""}
      </p>
      {cursor && (
        <button disabled={loading} onClick={() => void load(cursor)}>
          加载更多任务
        </button>
      )}
      {error && (
        <button
          disabled={loading}
          onClick={() => void load(failedPage.current ?? null)}
        >
          重试读取任务
        </button>
      )}
    </section>
  );
}
