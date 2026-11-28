export type Node = {
  relative_path: string;
  kind: "FILE" | "DIRECTORY";
  recursive?: boolean;
};
export type Selection = {
  format_version: 1;
  include: Node[];
  exclude: Node[];
  filters: {
    extensions: string[];
    min_bytes: number;
    max_bytes: number | null;
    modified_from: string | null;
    modified_before: string | null;
  };
};
export const emptySelection = (): Selection => ({
  format_version: 1,
  include: [],
  exclude: [],
  filters: {
    extensions: ["jpeg", "jpg", "png", "webp"],
    min_bytes: 0,
    max_bytes: null,
    modified_from: null,
    modified_before: null,
  },
});
export type Context = {
  mode: string;
  source_set_id: string;
  activation_revision: number;
  source_registry_revision: number;
  legacy_profile_id: string | null;
  members: { source_id: string; profile_id: string; fingerprint: string }[];
};
export type Options = {
  auto_process_new: boolean;
  max_bytes: number;
  source_context: Context | null;
  source_names: Record<string, string>;
  tagging_reason: string | null;
};
export type Action = { allowed: boolean; reason_code?: string | null };
export type Preparation = {
  preparation_id: string;
  library_id: string;
  revision: number;
  state: string;
  manifest_hash: string;
  expires_at: number | null;
  selection: Selection;
  accepted_batch_id: string | null;
  counts: {
    hashed?: number;
    enumerated?: number;
    read_bytes?: number;
    skipped_by_reason?: Record<string, number>;
  };
  error: { code: string; message: string } | null;
  available_actions: { accept: Action; cancel: Action };
};
export type Batch = {
  batch_id: string;
  preparation_id: string;
  library_id: string;
  selection: Selection;
  revision: number;
  state: string;
  ingest_state: string;
  tagging_state: string;
  publication_state: string;
  result_id: string | null;
  requested_mode: string;
  cancel_requested: boolean;
  error_code: string | null;
  tag_error_code?: string | null;
  counts: {
    succeeded: number;
    failed: number;
    total_paths: number;
    unique_assets: number;
    unprocessed: number;
  };
  source_context?: Context;
  source_names?: Record<string, string>;
  source_progress?: {
    source_id: string;
    job_id: string;
    run_id?: string;
    error_code?: string | null;
    state: string;
    succeeded_pairs: number;
    failed_pairs: number;
    pending_pairs: number;
    reused_pairs: number;
  }[];
  available_actions: { cancel: Action; retry: Action };
  tag_exclusions?: { asset_id: string; reason: string }[];
};
export type Item = {
  relative_path?: string;
  asset_id?: string;
  sha256?: string;
  state?: string;
  error_code?: string;
  size?: number;
};
export type Page<T> = { items: T[]; next_cursor: string | null };
export const running = (state: string) =>
  ["QUEUED", "RUNNING", "WAITING", "WAITING_INGEST", "PUBLISHING"].includes(
    state,
  );
const labels: Record<string, string> = {
  HASHED_PENDING_DECODE: "指纹已记录，待解码验证",
  UNPROCESSED: "未处理",
  QUEUED: "排队中",
  RUNNING: "进行中",
  READY: "预检完成，待解码验证",
  EXPIRED: "预检已过期",
  ACCEPTED: "已接受",
  SUCCEEDED: "完成",
  FAILED: "失败",
  PARTIAL: "部分完成",
  CANCELLED: "已取消",
  NOT_PLANNED: "未计划",
  WAITING_INGEST: "等待入库",
  WAITING: "等待处理",
  PUBLISHING: "正在发布",
  NOT_REQUESTED: "未请求发布",
  PENDING: "已计算，尚未可检索",
  CURRENT: "当前可检索",
  PARTIAL_COVERAGE: "部分来源已可检索",
  STALE_CONTEXT: "来源已切换，本批结果仅缓存",
};
export const label = (s: string) => labels[s] || s;
export const bytes = (n: number) =>
  n < 1024
    ? `${n} B`
    : n < 1024 ** 2
      ? `${(n / 1024).toFixed(2)} KiB`
      : `${(n / 1024 ** 2).toFixed(2)} MiB`;
