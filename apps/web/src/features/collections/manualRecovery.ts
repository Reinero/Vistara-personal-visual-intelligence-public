import { APIError, canonical } from "../../shared/api";
import type { Album, MemberBatch, Selection } from "./manualTypes";
export const MANUAL_BOX = "pvi.manual.pending";
export type SafeBody = Record<string, unknown>;
export type Recovery = {
  path: string;
  kind:
    | "CREATE"
    | "ALBUM"
    | "SELECTION"
    | "ASSET_SELECTION"
    | "SELECTION_CANCEL"
    | "BATCH"
    | "CONTROL"
    | "LOOKUP";
  body?: SafeBody;
  needsName?: boolean;
  requestHash?: string;
  storeId?: string;
  albumId?: string;
  selectionId?: string;
  batchId?: string;
  inputIdentityHash?: string;
};
export type Result = Album | MemberBatch | Selection;
export async function hash(value: unknown) {
  const bytes = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(canonical(value)),
  );
  return Array.from(new Uint8Array(bytes), (b) =>
    b.toString(16).padStart(2, "0"),
  ).join("");
}
export function pendingManual() {
  try {
    const p = JSON.parse(sessionStorage.getItem("pvi.pending") || "null");
    if (p?.method !== "POST") return false;
    if (
      /^\/api\/manual-albums\/[^/]+\/member-selections\/[^/]+\/cancel$/.test(
        p.path,
      )
    )
      return true;
    if (
      /^\/api\/(?:manual-albums|manual-member-batches)(?:\/[^/]+(?:\/(?:rename|archive|restore|move-member|member-selection|cancel|retry))?)?$/.test(
        p.path,
      )
    )
      return true;
    const r = JSON.parse(sessionStorage.getItem(MANUAL_BOX) || "null");
    return (
      r?.path === p.path &&
      ["ASSET_SELECTION", "SELECTION_CANCEL"].includes(r.kind) &&
      /^\/api\/asset-selections(?:\/[^/]+\/cancel)?$/.test(p.path)
    );
  } catch {
    return false;
  }
}
export function restoreManual(): Recovery | null {
  if (!pendingManual()) return null;
  const p = JSON.parse(sessionStorage.getItem("pvi.pending")!);
  const lookup: Recovery = { path: p.path, kind: "LOOKUP" };
  try {
    const r = JSON.parse(sessionStorage.getItem(MANUAL_BOX) || "null");
    if (
      r?.path !== p.path ||
      r.requestHash !== p.request_hash ||
      !r.body ||
      typeof r.body !== "object" ||
      Array.isArray(r.body) ||
      ![
        "CREATE",
        "ALBUM",
        "SELECTION",
        "ASSET_SELECTION",
        "SELECTION_CANCEL",
        "BATCH",
        "CONTROL",
      ].includes(r.kind)
    )
      return lookup;
    const b = r.body,
      parts = r.path.split("/");
    const id = (v: unknown) =>
      typeof v === "string" && v.length > 0 && v.length <= 128;
    const natural = (v: unknown) => Number.isSafeInteger(v) && Number(v) >= 0;
    const positive = (v: unknown) => natural(v) && Number(v) > 0;
    const digest = (v: unknown) =>
      typeof v === "string" && /^[a-f0-9]{64}$/.test(v);
    const ids = (v: unknown) =>
      Array.isArray(v) &&
      v.length <= 10000 &&
      v.every(id) &&
      new Set(v).size === v.length;
    if (r.kind !== "CREATE" && !id(r.storeId)) return lookup;
    let valid = false;
    if (r.kind === "CREATE")
      valid =
        r.path === "/api/manual-albums" &&
        b.manual_album_schema_version === 1 &&
        r.needsName === true;
    if (r.kind === "ALBUM")
      valid =
        id(r.albumId) &&
        parts[2] === "manual-albums" &&
        parts[3] === r.albumId &&
        ["rename", "archive", "restore", "move-member"].includes(parts[4]) &&
        positive(b.expected_revision) &&
        (parts[4] !== "rename" || r.needsName === true) &&
        (parts[4] !== "move-member" ||
          (id(b.asset_id) &&
            (b.before_asset_id === null || id(b.before_asset_id))));
    if (r.kind === "SELECTION")
      valid =
        id(r.albumId) &&
        r.path === `/api/manual-albums/${r.albumId}/member-selection` &&
        b.selection_schema_version === 2 &&
        positive(b.expected_revision) &&
        b.expected_store_id === r.storeId &&
        natural(b.expected_catalog_revision) &&
        ["EXPLICIT_IDS", "CURRENT_PAGE", "ALL_MEMBERS"].includes(b.scope) &&
        ["VISIBLE", "ALL_IDENTITIES"].includes(b.visibility) &&
        ids(b.asset_ids) &&
        (b.scope === "ALL_MEMBERS"
          ? b.asset_ids.length === 0 && b.visibility === "ALL_IDENTITIES"
          : b.asset_ids.length > 0) &&
        (b.page_cursor === null ||
          (b.scope === "CURRENT_PAGE" && typeof b.page_cursor === "string")) &&
        positive(b.page_limit) &&
        b.page_limit <= 200 &&
        digest(r.inputIdentityHash);
    if (r.kind === "ASSET_SELECTION")
      valid =
        r.path === "/api/asset-selections" &&
        b.selection_schema_version === 1 &&
        b.scope === "EXPLICIT_IDS" &&
        ids(b.asset_ids) &&
        b.asset_ids.length > 0 &&
        b.page_cursor === null &&
        positive(b.page_limit) &&
        b.page_limit <= 200 &&
        b.expected_store_id === r.storeId &&
        natural(b.expected_catalog_revision) &&
        natural(b.expected_asset_user_revision) &&
        b.query &&
        typeof b.query === "object" &&
        !Array.isArray(b.query) &&
        digest(r.inputIdentityHash);
    if (r.kind === "SELECTION_CANCEL")
      valid =
        id(r.selectionId) &&
        positive(b.expected_revision) &&
        (r.path === `/api/asset-selections/${r.selectionId}/cancel` ||
          (id(r.albumId) &&
            r.path ===
              `/api/manual-albums/${r.albumId}/member-selections/${r.selectionId}/cancel`));
    if (r.kind === "BATCH")
      valid =
        r.path === "/api/manual-member-batches" &&
        b.member_batch_schema_version === 1 &&
        id(r.albumId) &&
        b.album_id === r.albumId &&
        id(r.selectionId) &&
        b.selection_id === r.selectionId &&
        positive(b.expected_album_revision) &&
        positive(b.expected_selection_revision) &&
        digest(b.snapshot_checksum) &&
        ["ADD", "REMOVE"].includes(b.operation);
    if (r.kind === "CONTROL")
      valid =
        id(r.batchId) &&
        id(r.albumId) &&
        parts[2] === "manual-member-batches" &&
        parts[3] === r.batchId &&
        ["cancel", "retry"].includes(parts[4]) &&
        positive(b.expected_revision) &&
        id(b.expected_attempt_id) &&
        positive(b.expected_album_revision);
    if (!valid) return lookup;
    return r;
  } catch {
    return lookup;
  }
}
export function verifyManual(result: Result, recovery: Recovery) {
  const bad = () => {
    throw new APIError(
      "MANUAL_CONTEXT_MISMATCH",
      "回执不属于原手动相册操作，请保留原请求查证",
      409,
    );
  };
  if (!result || typeof result !== "object") bad();
  const r = result as unknown as Record<string, unknown>;
  const receipt = result.operation_receipt;
  const legacySelection = recovery.path.startsWith("/api/asset-selections");
  if (!legacySelection) {
    if (
      !receipt ||
      (recovery.requestHash && receipt.request_hash !== recovery.requestHash) ||
      typeof receipt.changed !== "boolean"
    )
      bad();
  }
  const store =
    r.store_id || (r.context as { store_id?: string } | undefined)?.store_id;
  if (recovery.storeId && store !== recovery.storeId) bad();
  // Body hashes intentionally omit the URL. Opposite actions may have identical bodies,
  // so validate the original mutation's guaranteed state before any recovery-kind branch.
  const path = recovery.path.split("/");
  if (path[2] === "manual-albums") {
    if (path[4] === "archive" && r.state !== "ARCHIVED") bad();
    if (path[4] === "restore" && r.state !== "ACTIVE") bad();
  }
  if (recovery.path.endsWith("/cancel") && r.cancel_requested !== true) bad();
  if (
    path[2] === "manual-member-batches" &&
    path[4] === "retry" &&
    (r.state !== "QUEUED" ||
      r.job_state !== "QUEUED" ||
      r.cancel_requested !== false)
  )
    bad();
  if (recovery.kind === "LOOKUP") {
    const p = recovery.path.split("/");
    const id = (v: unknown) =>
      typeof v === "string" && v.length > 0 && v.length <= 128;
    const revision = Number.isSafeInteger(r.revision) && Number(r.revision) > 0;
    const album = r.kind === "MANUAL" && id(r.album_id) && revision;
    const batch =
      id(r.batch_id) &&
      id(r.album_id) &&
      ["ADD", "REMOVE"].includes(String(r.operation)) &&
      revision;
    const selection = id(r.selection_id) && revision;
    let valid = false;
    if (p[2] === "manual-albums") {
      if (p.length === 3) valid = album && r.revision === 1;
      else if (["rename", "archive", "restore", "move-member"].includes(p[4]))
        valid = album && r.album_id === p[3];
      else if (p[4] === "member-selection" || p[4] === "member-selections")
        valid =
          selection &&
          r.selection_schema_version === 2 &&
          r.purpose === "MEMBER_REMOVE" &&
          r.album_id === p[3] &&
          (p[4] === "member-selection"
            ? r.revision === 1
            : p[6] === "cancel" && r.selection_id === p[5]);
    } else if (p[2] === "manual-member-batches") {
      valid =
        batch &&
        (p.length === 3
          ? r.revision === 1 && r.attempt_count === 1
          : r.batch_id === p[3] && ["cancel", "retry"].includes(p[4]));
    } else if (p[2] === "asset-selections") {
      valid =
        selection &&
        r.selection_schema_version === 1 &&
        (p.length === 3
          ? r.revision === 1
          : r.selection_id === p[3] && p[4] === "cancel");
    }
    if (!valid) bad();
    return;
  }
  const body = recovery.body!;
  if (recovery.kind === "CREATE") {
    if (
      r.kind !== "MANUAL" ||
      typeof r.album_id !== "string" ||
      r.revision !== 1
    )
      bad();
  } else if (recovery.kind === "ALBUM") {
    if (
      r.kind !== "MANUAL" ||
      r.album_id !== recovery.albumId ||
      receipt!.original_expected_revision !== body.expected_revision ||
      r.revision !== Number(body.expected_revision) + (receipt!.changed ? 1 : 0)
    )
      bad();
  } else if (
    recovery.kind === "SELECTION" ||
    recovery.kind === "ASSET_SELECTION"
  ) {
    if (typeof r.selection_id !== "string" || r.revision !== 1) bad();
    if (
      recovery.kind === "SELECTION" &&
      (r.purpose !== "MEMBER_REMOVE" ||
        r.album_id !== recovery.albumId ||
        r.album_revision !== body.expected_revision)
    )
      bad();
    if (
      recovery.inputIdentityHash &&
      r.input_identity_hash !== recovery.inputIdentityHash
    )
      bad();
  } else if (recovery.kind === "SELECTION_CANCEL") {
    if (
      r.selection_id !== recovery.selectionId ||
      r.revision !== Number(body.expected_revision) + 1
    )
      bad();
  } else if (recovery.kind === "BATCH") {
    if (
      typeof r.batch_id !== "string" ||
      r.album_id !== recovery.albumId ||
      r.selection_id !== recovery.selectionId ||
      r.snapshot_checksum !== body.snapshot_checksum ||
      r.operation !== body.operation ||
      r.revision !== 1 ||
      r.attempt_count !== 1
    )
      bad();
  } else if (recovery.kind === "CONTROL") {
    if (
      r.batch_id !== recovery.batchId ||
      r.album_id !== recovery.albumId ||
      r.revision !== Number(body.expected_revision) + 1 ||
      typeof r.latest_attempt_id !== "string" ||
      (recovery.path.endsWith("/cancel")
        ? r.latest_attempt_id !== body.expected_attempt_id
        : r.latest_attempt_id === body.expected_attempt_id)
    )
      bad();
  }
}
