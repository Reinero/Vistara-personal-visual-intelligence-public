import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import {
  APIError,
  request,
  getSessionRevision,
  subscribeSessionRevision,
} from "../../shared/api";

type Props = {
  storeId: string;
  selectionId: string;
  revision: number;
  checksum: string;
  disabled: boolean;
  navigate: (route: string) => void;
};

export function validateBackfillReceipt(
  value: unknown,
  selectionId: string,
): string {
  const result = value as { job_id?: unknown; selection_id?: unknown } | null;
  if (
    !result ||
    result.selection_id !== selectionId ||
    typeof result.job_id !== "string" ||
    !/^[A-Za-z0-9_-]+$/.test(result.job_id)
  )
    throw new APIError(
      "RENDITION_RECEIPT_MISMATCH",
      "预览任务回执与固定选择不一致，请沿原请求重试",
      409,
    );
  return result.job_id;
}

/** Cache preparation does not consume the fixed selection's organization usage. */
export function PreparePreviews(props: Props) {
  const session = useSyncExternalStore(
    subscribeSessionRevision,
    getSessionRevision,
  );
  return (
    <PreparationIntent
      key={`${session}:${props.storeId}:${props.selectionId}`}
      {...props}
    />
  );
}
function PreparationIntent({
  selectionId,
  revision,
  checksum,
  disabled,
  navigate,
}: Props) {
  const intent = useRef<{ key: string; body: object } | null>(null);
  const running = useRef(false);
  const alive = useRef(true),
    controller = useRef<AbortController | null>(null);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      controller.current?.abort();
    };
  }, []);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [job, setJob] = useState<string | null>(null);
  async function prepare() {
    if (disabled || running.current || !alive.current) return;
    running.current = true;
    setBusy(true);
    setError("");
    intent.current ??= {
      key: crypto.randomUUID(),
      body: {
        selection_id: selectionId,
        expected_revision: revision,
        snapshot_checksum: checksum,
        recipe_id: "fit1600",
      },
    };
    const requestController = new AbortController();
    controller.current = requestController;
    try {
      const result = await request<unknown>("/api/browse/renditions/backfill", {
        method: "POST",
        signal: requestController.signal,
        headers: {
          "Content-Type": "application/json",
          "Idempotency-Key": intent.current.key,
        },
        body: JSON.stringify(intent.current.body),
      });
      const accepted = validateBackfillReceipt(result, selectionId);
      if (alive.current && !requestController.signal.aborted) setJob(accepted);
    } catch (e) {
      if (alive.current && !requestController.signal.aborted)
        setError((e as Error).message);
    } finally {
      running.current = false;
      if (alive.current) setBusy(false);
    }
  }
  return (
    <div>
      {job ? (
        <>
          <p>屏幕预览准备任务已提交；可在任务中心查看进度、取消或重试。</p>
          <button onClick={() => navigate("jobs")}>打开任务中心</button>
        </>
      ) : (
        <button disabled={disabled || busy} onClick={() => void prepare()}>
          {busy
            ? "正在提交预览任务…"
            : error
              ? "重试准备屏幕预览"
              : "准备屏幕预览"}
        </button>
      )}
      {error && <p role="alert">{error}。重试会沿用同一任务请求。</p>}
    </div>
  );
}
