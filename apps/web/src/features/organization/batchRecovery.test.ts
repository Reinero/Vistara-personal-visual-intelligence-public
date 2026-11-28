import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  BATCH_BOX,
  BATCH_PATH,
  digest,
  restoreBatch,
  verifyBatchReceipt,
  type Recovery,
} from "./batchRecovery";
import type { Batch } from "./batchTypes";
beforeEach(() => {
  const values = new Map<string, string>();
  vi.stubGlobal("sessionStorage", {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, value),
    removeItem: (key: string) => values.delete(key),
  });
});
afterEach(() => vi.unstubAllGlobals());
it("damaged or incomplete owner metadata retains lookup-only recovery", () => {
  sessionStorage.setItem(
    "pvi.pending",
    JSON.stringify({
      method: "POST",
      path: BATCH_PATH,
      idempotency_key: "key",
    }),
  );
  for (const value of [
    "{broken",
    JSON.stringify({ kind: "ACCEPT", path: BATCH_PATH, base: {} }),
  ]) {
    sessionStorage.setItem(BATCH_BOX, value);
    expect(restoreBatch()).toEqual({ kind: "LOOKUP", path: BATCH_PATH });
    expect(sessionStorage.getItem("pvi.pending")).toContain("key");
  }
});
it("a different command or data directory cannot acknowledge an accepted batch", () => {
  const recovery: Recovery = {
    kind: "ACCEPT",
    path: BATCH_PATH,
    commandChecksum: "original",
    storeId: "store",
    base: {
      batch_schema_version: 1,
      selection_id: "selection",
      snapshot_checksum: "snapshot",
      expected_selection_revision: 2,
      command: { operation: "REPLACE_NOTE", favorite: null, note: null },
    },
  };
  const result = {
    batch_id: "batch",
    store_id: "store",
    command_checksum: "original",
    selection_id: "selection",
    snapshot_checksum: "snapshot",
    operation: "REPLACE_NOTE",
    phase: "APPLY",
    revision: 1,
    attempt_count: 1,
    latest_attempt_id: "attempt",
    favorite: null,
  } as Batch;
  expect(() => verifyBatchReceipt(result, recovery)).not.toThrow();
  expect(() =>
    verifyBatchReceipt({ ...result, revision: 2 }, recovery),
  ).toThrow("原请求");
  expect(() =>
    verifyBatchReceipt({ ...result, attempt_count: 2 }, recovery),
  ).toThrow("原请求");
  expect(() =>
    verifyBatchReceipt({ ...result, command_checksum: "wrong" }, recovery),
  ).toThrow("原请求");
  expect(() =>
    verifyBatchReceipt({ ...result, store_id: "other" }, recovery),
  ).toThrow("原请求");
});
it("cancel receipts bind the original attempt and undo receipts cannot report APPLY", () => {
  const recovery: Recovery = {
    kind: "CONTROL",
    path: BATCH_PATH + "/batch/cancel",
    body: { expected_revision: 2, expected_attempt_id: "attempt" },
    commandChecksum: "hash",
    storeId: "store",
    phase: "UNDO",
  };
  const result = {
    batch_id: "batch",
    store_id: "store",
    command_checksum: "hash",
    phase: "UNDO",
    latest_attempt_id: "attempt",
    revision: 3,
  } as Batch;
  expect(() => verifyBatchReceipt(result, recovery)).not.toThrow();
  expect(() =>
    verifyBatchReceipt({ ...result, latest_attempt_id: "other" }, recovery),
  ).toThrow("原请求");
  expect(() =>
    verifyBatchReceipt({ ...result, phase: "APPLY" }, recovery),
  ).toThrow("原请求");
});
it("command hashes preserve exact Unicode note and null fields", async () => {
  const value = { operation: "REPLACE_NOTE", favorite: null, note: "测试😀\n" };
  expect(await digest(value)).toBe(
    await digest({
      note: value.note,
      favorite: null,
      operation: value.operation,
    }),
  );
  expect(await digest(value)).not.toBe(
    await digest({ ...value, note: value.note.trim() }),
  );
  expect(await digest(value)).not.toBe(
    await digest({ operation: value.operation, note: value.note }),
  );
});

it("rejects a later retry receipt even when owner command and phase match", () => {
  const recovery: Recovery = {
    kind: "CONTROL",
    path: BATCH_PATH + "/batch/retry",
    body: { expected_revision: 2, expected_attempt_id: "old-attempt" },
    commandChecksum: "hash",
    storeId: "store",
    phase: "APPLY",
  };
  const result = {
    batch_id: "batch",
    store_id: "store",
    command_checksum: "hash",
    phase: "APPLY",
    latest_attempt_id: "later-attempt",
    revision: 4,
  } as Batch;
  expect(() => verifyBatchReceipt(result, recovery)).toThrow("原请求");
});
