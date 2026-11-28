export type Project = {
  project_id: string;
  name: string;
  state: string;
  revision: number;
  annotation_revision: number;
  pool_hash: string;
  query_set_hash: string;
  protocol_version: string;
  pool_count: number;
  job_id: string;
  progress: {
    total: number;
    graded: number;
    skipped: number;
    unjudged: number;
    blocked: number;
  };
  query_counts: Record<string, number>;
  open_issues: number;
  available_actions: {
    activate: { allowed: boolean; reason_code: string | null };
    annotate: { allowed: boolean; reason_code: string | null };
  };
};
export type AnnotationQuery = {
  query_version: string;
  text: string;
  language: string;
  category: string;
  intent_id: string;
  review_status: string;
  revision: number;
};
export type Item = {
  item_id: string;
  query_version: string;
  asset_id: string;
  query_text: string;
  review_status: string;
  state: string;
  availability: string;
  grade: number | null;
  revision: number;
  ordinal: number;
  current_effective_event_id: string | null;
  width: number;
  height: number;
};
export type Issue = {
  query_resolution?: string | null;
  issue_id: string;
  description: string;
  type: string;
  state: string;
  revision: number;
  resolution: string | null;
  comments: { comment_id: string; text: string }[];
};
export type Event = {
  event_id: string;
  kind: string;
  grade: number | null;
  decision: string | null;
  created_at: string;
};
export type Page<T> = { items: T[]; next_cursor: string | null };
export const API = "/api/evaluation/annotation-projects";
export const names: Record<string, string> = {
  PREPARING: "准备中",
  PREPARE_FAILED: "准备失败或已取消",
  DRAFT: "草案 / 可试标",
  ACTIVE: "标注中",
  COMPLETED: "判断覆盖完成",
  ARCHIVED: "已归档",
  INVALID: "已失效",
  PENDING: "待审核",
  ACCEPTED: "已接受",
  REJECTED: "已拒绝",
  UNJUDGED: "未判断",
  GRADED: "已评分",
  SKIPPED: "已跳过",
  OPEN: "待处理",
  RESOLVED: "已解决",
  DISMISSED: "已忽略",
};

Object.assign(names, {
  COLOR: "颜色",
  SCENE: "场景",
  COMPOSITION: "构图",
  CHARACTER: "角色",
  OTHER: "其他",
  QUERY_AMBIGUOUS: "查询含糊",
  QUERY_NOT_USEFUL: "不符合检索需要",
  TRANSLATION_MISMATCH: "中英语义不一致",
  IMAGE_PROBLEM: "图片问题",
  GRADE: "评分",
  SKIP: "跳过",
  CORRECT: "修正",
  RETRACT: "撤销",
});
