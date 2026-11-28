import { useEffect, useRef, useState } from "react";
import { APIError, request } from "../../shared/api";
import { MANUAL_BATCHES as BATCHES } from "./manualRoute";
import type { ManualControllerContext } from "./manualControllerTypes";
import type { Recovery, Result } from "./manualRecovery";
import type { Attempt, BatchItem, MemberBatch } from "./manualTypes";
import { useManualPagedRead, type ManualPage } from "./useManualPagedRead";

type ResultPage = ManualPage<BatchItem> & {
  batch_id: string;
  revision: number;
};
/** Owns batch/history reads, attempt progress, and only cancel/retry mutations. */
export function useManualBatchController({
  route,
  supported,
  enabled,
  dataKey,
  writes,
  fail,
  readAccepted,
}: ManualControllerContext) {
  const [batch, setBatch] = useState<MemberBatch | null>(null),
    [readable, setReadable] = useState(false),
    [reading, setReading] = useState(false);
  const [attempts, setAttempts] = useState<Attempt[]>([]),
    [attemptError, setAttemptError] = useState("");
  const alive = useRef(true),
    sequence = useRef(0),
    attemptSequence = useRef(0),
    currentId = useRef(route.batchId);
  const flight = useRef<{ id: string; ticket: number } | null>(null);
  currentId.current = route.batchId;
  const history = useManualPagedRead<MemberBatch, ManualPage<MemberBatch>>({
    ownerKey: route.view === "batch-history" ? "manual-batch-history" : null,
    preservePrefix: false,
    readPage: (cursor, signal) =>
      request(
        `${BATCHES}?limit=20${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
        { signal },
      ),
  });
  const results = useManualPagedRead<BatchItem, ResultPage>({
    ownerKey: route.batchId ? `manual-batch:${route.batchId}` : null,
    readPage: (cursor, signal) =>
      request(
        `${BATCHES}/${route.batchId}/items?limit=50${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
        { signal },
      ),
    validatePage: (value) => {
      if (
        !batch ||
        value.batch_id !== route.batchId ||
        value.revision !== batch.revision
      )
        throw new APIError(
          "MANUAL_CONTEXT_MISMATCH",
          "成员批次结果版本已变化",
          409,
        );
    },
  });
  function invalidate() {
    sequence.current++;
    attemptSequence.current++;
    flight.current = null;
    setReading(false);
    setReadable(false);
    results.invalidate();
    history.invalidate();
  }
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      sequence.current++;
      attemptSequence.current++;
      flight.current = null;
    };
  }, []);
  async function refresh(id = currentId.current) {
    if (!id || !supported || flight.current?.id === id) return;
    const ticket = ++sequence.current;
    flight.current = { id, ticket };
    setReading(true);
    try {
      const value = await request<MemberBatch>(`${BATCHES}/${id}`);
      if (
        !alive.current ||
        ticket !== sequence.current ||
        currentId.current !== id
      )
        return;
      if (value.batch_id !== id)
        throw new APIError(
          "MANUAL_CONTEXT_MISMATCH",
          "批次读取归属不一致",
          409,
        );
      setBatch(value);
      setReadable(true);
      readAccepted();
      return true;
    } catch (e) {
      if (alive.current && ticket === sequence.current) {
        setReadable(false);
        fail(e);
      }
      return false;
    } finally {
      if (flight.current?.ticket === ticket) flight.current = null;
      if (alive.current && ticket === sequence.current) setReading(false);
    }
  }
  async function refreshAttempts() {
    if (!route.batchId || !supported) return;
    const id = route.batchId,
      ticket = ++attemptSequence.current;
    setAttemptError("");
    try {
      const value = await request<{ batch_id: string; items: Attempt[] }>(
        `${BATCHES}/${id}/attempts`,
      );
      if (
        !alive.current ||
        ticket !== attemptSequence.current ||
        currentId.current !== id
      )
        return;
      if (value.batch_id !== id)
        throw new APIError(
          "MANUAL_CONTEXT_MISMATCH",
          "尝试历史归属不一致",
          409,
        );
      setAttempts(value.items);
    } catch (e) {
      if (alive.current && ticket === attemptSequence.current)
        setAttemptError((e as Error).message);
    }
  }
  async function refreshResults(cursor: string | null = null) {
    await results.load(cursor);
    await refreshAttempts();
  }
  useEffect(() => {
    invalidate();
    setBatch(null);
    setAttempts([]);
    setAttemptError("");
    if (!supported) return;
    if (route.batchId) void refresh();
    else if (route.view === "batch-history") void history.load();
  }, [route.raw, supported]);
  useEffect(() => {
    if (supported && !writes.locked && route.batchId) void refresh();
  }, [enabled, dataKey]);
  useEffect(() => {
    if (
      !batch ||
      !readable ||
      writes.locked ||
      !route.batchId ||
      !["QUEUED", "RUNNING"].includes(batch.state)
    )
      return;
    const timer = setInterval(() => void refresh(), 1500);
    return () => clearInterval(timer);
  }, [batch?.state, route.batchId, readable, writes.locked]);
  useEffect(() => {
    if (batch && readable && route.batchId) void refreshResults();
  }, [
    route.batchId,
    batch?.revision,
    batch?.latest_attempt_id,
    batch?.state,
    batch?.attempt_progress.processed,
    readable,
  ]);
  function acknowledge(value: Result, _recovery: Recovery) {
    if ("batch_id" in value) {
      setBatch(value);
      currentId.current = value.batch_id;
    }
  }
  async function control(action: "cancel" | "retry") {
    if (
      !batch ||
      !readable ||
      writes.locked ||
      !batch.available_actions[action].allowed ||
      (action === "retry" && !enabled)
    )
      return;
    const path = `${BATCHES}/${batch.batch_id}/${action}`,
      body = {
        expected_revision: batch.revision,
        expected_attempt_id: batch.latest_attempt_id,
        expected_album_revision: batch.current_album_revision,
      };
    await writes.write(path, body, {
      path,
      kind: "CONTROL",
      body,
      batchId: batch.batch_id,
      albumId: batch.album_id,
      storeId: batch.store_id,
    });
  }
  return {
    batch: route.batchId && batch?.batch_id === route.batchId ? batch : null,
    readable,
    reading,
    attempts,
    history,
    results,
    itemError: results.error || attemptError,
    invalidate,
    refresh,
    refreshResults,
    acknowledge,
    control,
  };
}
export type ManualBatchController = ReturnType<typeof useManualBatchController>;
