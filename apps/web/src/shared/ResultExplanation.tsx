export type Evidence = {
  origin: string;
  raw_tag?: string;
  display_name?: string;
  concept_id?: string;
  score: number | null;
  prediction_id?: string;
  observation_id?: string;
  event_ids?: string[];
  source_id?: string;
  profile_id?: string;
  threshold?: number;
};
export type Explained = {
  matched_evidence?: Evidence[];
  channel_ranks?: { visual: number | null; tags: number | null };
  projection_coverage?: string | Record<string, string>;
  match_explanation?: { kind: string; truth: boolean | null };
};
export function ResultExplanation({ hit }: { hit: Explained }) {
  return (
    <details className="result-explanation">
      <summary>为何命中</summary>
      {hit.channel_ranks && (
        <p>
          视觉排序 {hit.channel_ranks.visual ?? "未使用"} · 标签通道{" "}
          {hit.channel_ranks.tags ?? "未命中"}
        </p>
      )}
      {hit.matched_evidence?.length ? (
        hit.matched_evidence.map((e, i) => (
          <p key={i}>
            {e.origin === "MODEL" ? "模型预测" : "人工确认"} ·{" "}
            {e.display_name || e.raw_tag || e.concept_id}
            {e.score !== null
              ? ` · 分数 ${e.score.toFixed(3)}（非正确率）`
              : ""}
            <small>
              {e.source_id
                ? ` 来源 ${e.source_id.slice(0, 8)} · profile ${e.profile_id?.slice(0, 8)} · 阈值 ${e.threshold ?? "未知"}`
                : ""}{" "}
              · 证据{" "}
              {(e.observation_id || e.event_ids?.[0] || "直接确认").slice(0, 8)}
            </small>
          </p>
        ))
      ) : (
        <p>
          {hit.channel_ranks?.visual
            ? "由视觉通道召回；当前没有正向标签命中证据。"
            : "通过当前范围和布尔条件；否定条件不代表存在正向标签证据。"}
        </p>
      )}
      <p>
        预测覆盖：
        {typeof hit.projection_coverage === "object"
          ? Object.entries(hit.projection_coverage)
              .map(([id, state]) => `${id.slice(0, 8)}：${state}`)
              .join("；")
          : hit.projection_coverage || "未使用标签投影"}
      </p>
    </details>
  );
}
