export type Permission = { allowed: boolean; reason_code?: string | null };
export type Receipt = {
  request_hash: string;
  changed: boolean;
  event_id: string | null;
  original_expected_revision: number | null;
};
export type Album = {
  album_id: string;
  kind: "MANUAL";
  name: string;
  state: "ACTIVE" | "ARCHIVED";
  revision: number;
  member_count: number;
  visible_count: number | null;
  unavailable_count: number | null;
  counts_status: "READY" | "DISABLED";
  active_batch_id: string | null;
  store_id: string;
  available_actions: Record<
    "rename" | "archive" | "restore" | "move" | "member_selection" | "accept",
    Permission
  >;
  operation_receipt?: Receipt;
};
export type Member = {
  asset_id: string;
  position: number;
  ordinal?: number;
  eligibility: string;
  sha256?: string;
  display_name?: string;
  width?: number;
  height?: number;
  format?: string;
};
export type MemberPage = {
  album_id: string;
  album_revision: number;
  visibility: "VISIBLE" | "ALL_IDENTITIES";
  catalog_revision: number;
  store_id: string;
  items: Member[];
  next_cursor: string | null;
};
export type Selection = {
  selection_id: string;
  selection_schema_version?: number;
  purpose?: string;
  album_id?: string;
  album_revision?: number;
  revision: number;
  state: string;
  snapshot_checksum: string | null;
  item_count: number | null;
  input_identity_hash: string;
  context: { store_id: string; catalog: number };
  job_state: string;
  cancel_requested: boolean;
  available_actions: { cancel: Permission; execute: Permission };
  usage: { owner: string; batch_id: string } | null;
  error: { code: string; message: string } | null;
  operation_receipt?: Receipt;
};
export type Counts = {
  total: number;
  success: number;
  no_change: number;
  skipped: number;
  failed: number;
  unprocessed: number;
};
export type MemberBatch = {
  batch_id: string;
  revision: number;
  album_id: string;
  selection_id: string;
  snapshot_checksum: string;
  command_checksum: string;
  store_id: string;
  operation: "ADD" | "REMOVE";
  latest_attempt_id: string;
  job_id: string;
  job_state: string;
  state: string;
  cancel_requested: boolean;
  counts: Counts;
  attempt_progress: { processed: number; total: number };
  attempt_count: number;
  album_revision_at_accept: number;
  current_album_revision: number;
  error: { code: string; message: string } | null;
  available_actions: { cancel: Permission; retry: Permission };
  operation_receipt?: Receipt;
};
export type BatchItem = {
  asset_id: string;
  ordinal: number;
  outcome: string;
  reason_code: string | null;
  event_id: string | null;
  attempt_id: string | null;
};
export type Attempt = {
  attempt_id: string;
  sequence?: number;
  ordinal?: number;
  job_state: string;
  target_count: number;
  retry_of_attempt_id: string | null;
};
export const jobText: Record<string, string> = {
  QUEUED: "已排队，等待工作进程",
  RUNNING: "处理中",
  SUCCEEDED: "处理完成",
  PARTIAL: "部分完成",
  FAILED: "处理失败",
  CANCELLED: "后续处理已取消",
};
export const outcomeText: Record<string, string> = {
  SUCCESS: "已保存",
  NO_CHANGE: "无需变化",
  SKIPPED: "资格跳过",
  FAILED: "技术失败",
  UNPROCESSED: "尚未处理",
};
