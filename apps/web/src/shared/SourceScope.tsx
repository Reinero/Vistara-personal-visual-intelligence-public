import { useEffect, useState } from "react";
import { APIError, request } from "./api";

export type PredictionScope = {
  selection: "ALL_ACTIVE" | "FIXED_SOURCES";
  source_ids: string[];
  support: "ANY" | "ALL";
};
export const allSources = (): PredictionScope => ({
  selection: "ALL_ACTIVE",
  source_ids: [],
  support: "ANY",
});
export type SourceState = {
  active_source_set_id: string | null;
  projection_id: string | null;
  activation_revision: number;
  projection_format: string;
  valid: boolean;
  reason_code: string | null;
  members: { source_id: string; profile_id: string }[];
};
export function queryFields(
  label: string,
  prediction: PredictionScope,
  modern: boolean,
) {
  return {
    query_schema_version: modern ? 3 : 2,
    label_scope: label,
    ...(modern
      ? { prediction_scope: label === "CONFIRMED" ? null : prediction }
      : {}),
  };
}
export function useSourceState(
  enabled: boolean,
  key: string,
  onError?: (e: unknown) => void,
) {
  const [state, setState] = useState<SourceState | null>(null);
  const [names, setNames] = useState<Record<string, string>>({});
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  const discoveryKey = JSON.stringify([enabled, key, refresh]);
  const [discovery, setDiscovery] = useState<{
    key: string;
    status: "loading" | "ready" | "unsupported" | "error" | "disabled";
  }>({ key: "", status: "disabled" });
  useEffect(() => {
    const focus = () => setRefresh((n) => n + 1);
    window.addEventListener("focus", focus);
    return () => window.removeEventListener("focus", focus);
  }, []);
  useEffect(() => {
    let live = true;
    if (!enabled) {
      setState(null);
      setDiscovery({ key: discoveryKey, status: "disabled" });
      return;
    }
    setDiscovery({ key: discoveryKey, status: "loading" });
    const missingEndpoint = (e: unknown) =>
      e instanceof APIError && [404, 405].includes(e.status);
    void Promise.all([
      request<SourceState>("/api/tags/source-set-state").catch((e) => {
        if (missingEndpoint(e)) return null;
        throw e;
      }),
      request<{ items: { source_id: string; display_name: string }[] }>(
        "/api/tags/model-sources?limit=200",
      ).catch((e) => {
        if (missingEndpoint(e)) return { items: [] };
        throw e;
      }),
    ])
      .then(([s, sources]) => {
        if (!live) return;
        setState(s);
        setNames(
          Object.fromEntries(
            (sources.items || []).map((v) => [v.source_id, v.display_name]),
          ),
        );
        setError("");
        setDiscovery({
          key: discoveryKey,
          status: s === null ? "unsupported" : "ready",
        });
      })
      .catch((e) => {
        if (!live) return;
        setError((e as Error).message);
        setDiscovery({ key: discoveryKey, status: "error" });
        if (e instanceof APIError && e.status === 401) {
          setState(null);
          onError?.(e);
        }
      });
    return () => {
      live = false;
    };
  }, [enabled, key, refresh]);
  const modern =
    state?.projection_format === "SOURCE_SET_V3" ||
    state?.members?.length === 0;
  return {
    state,
    names,
    modern,
    error,
    ready:
      enabled &&
      discovery.key === discoveryKey &&
      ["ready", "unsupported"].includes(discovery.status),
    loading:
      enabled &&
      (discovery.key !== discoveryKey || discovery.status === "loading"),
    unsupported:
      enabled &&
      discovery.key === discoveryKey &&
      discovery.status === "unsupported",
    refresh: () => setRefresh((n) => n + 1),
    adopt: (value: SourceState) => setState(value),
  };
}
export function SourceScope({
  value,
  onChange,
  labelScope,
  onLabelScope,
  source,
  disabled = false,
}: {
  value: PredictionScope;
  onChange: (v: PredictionScope) => void;
  labelScope: string;
  onLabelScope: (s: string) => void;
  source: ReturnType<typeof useSourceState>;
  disabled?: boolean;
}) {
  return (
    <fieldset
      className="source-scope"
      disabled={disabled || labelScope === "CONFIRMED"}
    >
      <legend>模型来源范围</legend>
      {source.error && <p role="alert">来源状态读取失败：{source.error}</p>}
      {!source.state?.active_source_set_id && (
        <p>尚未发布模型来源；可明确选择“仅已确认”，或在高级管理中准备发布。</p>
      )}
      {source.state?.projection_format === "LEGACY_SINGLE_PROFILE" &&
        source.state.active_source_set_id && (
          <p>旧单来源兼容模式。显式重建后才能使用多来源查询。</p>
        )}
      {source.modern && (
        <>
          <label>
            来源选择
            <select
              aria-label="模型来源选择"
              value={value.selection}
              onChange={(e) =>
                onChange({
                  ...value,
                  selection: e.target.value as PredictionScope["selection"],
                  source_ids: [],
                })
              }
            >
              <option value="ALL_ACTIVE">跟随所有已发布来源</option>
              <option value="FIXED_SOURCES">仅指定来源</option>
            </select>
          </label>
          {value.selection === "FIXED_SOURCES" && (
            <div>
              {source.state?.members.map((m) => (
                <label key={m.source_id}>
                  <input
                    type="checkbox"
                    checked={value.source_ids.includes(m.source_id)}
                    onChange={(e) =>
                      onChange({
                        ...value,
                        source_ids: e.target.checked
                          ? [...value.source_ids, m.source_id]
                          : value.source_ids.filter((id) => id !== m.source_id),
                      })
                    }
                  />
                  {source.names[m.source_id] || m.source_id}
                </label>
              ))}
              {!value.source_ids.length && (
                <p>请至少选择一个来源，不会自动改为所有来源。</p>
              )}
              {value.source_ids
                .filter(
                  (id) =>
                    !source.state?.members.some((m) => m.source_id === id),
                )
                .map((id) => (
                  <p key={id}>
                    原选来源已不可用：{source.names[id] || id}。请明确修改范围。
                  </p>
                ))}
            </div>
          )}
          <label>
            模型支持条件
            <select
              aria-label="模型支持条件"
              value={value.support}
              onChange={(e) => {
                onChange({
                  ...value,
                  support: e.target.value as "ANY" | "ALL",
                });
                if (e.target.value === "ALL") onLabelScope("PREDICTED");
              }}
            >
              <option value="ANY">至少一个模型支持</option>
              <option value="ALL">所有所选模型都支持</option>
            </select>
          </label>
          <p>
            {labelScope === "EFFECTIVE"
              ? "人工确认也可命中；模型分数不混合。"
              : "只看模型判断，人工确认不算模型支持。"}{" "}
            NOT 遇未知仍为未知。
          </p>
        </>
      )}
    </fieldset>
  );
}
