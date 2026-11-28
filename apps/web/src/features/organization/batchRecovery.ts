import { APIError, canonical } from "../../shared/api";
import type { AcceptBody, Batch, ControlBody, Phase } from "./batchTypes";

export const BATCH_BOX = "pvi.organization-batch.pending";
export const BATCH_PATH = "/api/organization-batches";
export type Recovery =
  | {
      kind: "ACCEPT";
      path: string;
      base: AcceptBody;
      commandChecksum: string;
      storeId: string;
    }
  | {
      kind: "CONTROL";
      path: string;
      body: ControlBody;
      commandChecksum: string;
      storeId: string;
      phase: Phase;
    }
  | { kind: "LOOKUP"; path: string };
export function pendingOrganizationBatch() {
  try {
    const p = JSON.parse(sessionStorage.getItem("pvi.pending") || "null");
    return (
      p?.method === "POST" &&
      /^\/api\/organization-batches(?:\/[^/]+\/(?:cancel|retry|undo))?$/.test(
        p.path,
      )
    );
  } catch {
    return false;
  }
}
export function restoreBatch(): Recovery | null {
  if (!pendingOrganizationBatch()) return null;
  const p = JSON.parse(sessionStorage.getItem("pvi.pending")!);
  const fallback: Recovery = { kind: "LOOKUP", path: p.path };
  try {
    const r = JSON.parse(sessionStorage.getItem(BATCH_BOX) || "null");
    if (
      r?.path !== p.path ||
      typeof r.storeId !== "string" ||
      !/^[a-f0-9]{64}$/.test(r.commandChecksum)
    )
      return fallback;
    if (
      r.kind === "CONTROL" &&
      /^\/api\/organization-batches\/[^/]+\/(cancel|retry|undo)$/.test(
        r.path,
      ) &&
      Number.isSafeInteger(r.body?.expected_revision) &&
      r.body.expected_revision > 0 &&
      typeof r.body?.expected_attempt_id === "string" &&
      ["APPLY", "UNDO"].includes(r.phase)
    )
      return r;
    const b = r.base;
    if (
      r.kind === "ACCEPT" &&
      r.path === BATCH_PATH &&
      b?.batch_schema_version === 1 &&
      typeof b.selection_id === "string" &&
      /^[a-f0-9]{64}$/.test(b.snapshot_checksum) &&
      Number.isSafeInteger(b.expected_selection_revision) &&
      b.expected_selection_revision > 0 &&
      ["SET_FAVORITE", "REPLACE_NOTE", "CLEAR_NOTE"].includes(
        b.command?.operation,
      ) &&
      b.command.note === null &&
      (b.command.operation === "SET_FAVORITE"
        ? typeof b.command.favorite === "boolean"
        : b.command.favorite === null)
    )
      return r;
    return fallback;
  } catch {
    return fallback;
  }
}
export async function digest(value: unknown) {
  const bytes = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(canonical(value)),
  );
  return Array.from(new Uint8Array(bytes), (b) =>
    b.toString(16).padStart(2, "0"),
  ).join("");
}
export function verifyBatchReceipt(result: Batch, recovery: Recovery) {
  const reject = () => {
    throw new APIError(
      "BATCH_CONTEXT_MISMATCH",
      "批次回执与原请求不一致，请保留原请求查证",
      409,
    );
  };
  if (
    !result ||
    typeof result.batch_id !== "string" ||
    !result.batch_id ||
    typeof result.latest_attempt_id !== "string" ||
    !result.latest_attempt_id ||
    !Number.isSafeInteger(result.revision) ||
    result.revision < 1
  )
    reject();
  if (
    recovery.path !== BATCH_PATH &&
    recovery.path.split("/")[3] !== result.batch_id
  )
    reject();
  if (
    recovery.path === BATCH_PATH &&
    (result.revision !== 1 || result.attempt_count !== 1)
  )
    reject();
  if (recovery.kind === "LOOKUP") return;
  if (
    result.command_checksum !== recovery.commandChecksum ||
    result.store_id !== recovery.storeId
  )
    reject();
  if (recovery.kind === "ACCEPT") {
    if (
      result.selection_id !== recovery.base.selection_id ||
      result.snapshot_checksum !== recovery.base.snapshot_checksum ||
      result.operation !== recovery.base.command.operation ||
      result.phase !== "APPLY" ||
      result.favorite !== recovery.base.command.favorite
    )
      reject();
  } else {
    if (
      result.phase !== recovery.phase ||
      result.revision !== recovery.body.expected_revision + 1 ||
      (!recovery.path.endsWith("/cancel") &&
        result.latest_attempt_id === recovery.body.expected_attempt_id) ||
      (recovery.path.endsWith("/cancel") &&
        result.latest_attempt_id !== recovery.body.expected_attempt_id)
    )
      reject();
  }
}
