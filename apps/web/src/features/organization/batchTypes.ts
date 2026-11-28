export type Phase = "APPLY" | "UNDO";
export type Command = {
  operation: "SET_FAVORITE" | "REPLACE_NOTE" | "CLEAR_NOTE";
  favorite: boolean | null;
  note: string | null;
};
export type Counts = {
  total: number;
  success: number;
  no_change: number;
  skipped: number;
  conflict: number;
  failed: number;
  unprocessed: number;
};
export type Action = { allowed: boolean; reason_code?: string | null };
export type Batch = {
  batch_id: string;
  revision: number;
  selection_id: string;
  snapshot_checksum: string;
  store_id: string;
  command_checksum: string;
  operation: Command["operation"];
  favorite: boolean | null;
  phase: Phase;
  state: string;
  latest_attempt_id: string;
  job_id: string;
  job_state: string;
  cancel_requested: boolean;
  counts: Counts;
  apply_counts: Counts;
  undo_counts: Counts;
  original_target_count: number;
  attempt_progress: { processed: number; total: number };
  attempt_count: number;
  available_actions: { cancel: Action; retry: Action; undo: Action };
  error: { code: string; message: string } | null;
};
export type Selection = {
  selection_id: string;
  revision: number;
  state: string;
  snapshot_checksum: string | null;
  item_count: number | null;
  context: { store_id: string };
  usage: { owner: string; batch_id: string; command_checksum: string } | null;
  available_actions: { execute: Action };
};
export type AcceptBody = {
  batch_schema_version: 1;
  selection_id: string;
  snapshot_checksum: string;
  expected_selection_revision: number;
  command: Command;
};
export type ControlBody = {
  expected_revision: number;
  expected_attempt_id: string;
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
  ordinal: number;
  mode: Phase;
  job_id: string;
  job_state: string;
  target_count: number;
  retry_of_attempt_id: string | null;
};
