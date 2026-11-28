import { useEffect, useRef, useState } from "react";
import { request } from "./api";
import { PredictionScope, queryFields } from "./SourceScope";
export type Node =
  | { kind: "predicate"; field: string; value: string }
  | { kind: "group"; op: "AND" | "OR"; children: Node[] }
  | { kind: "not"; child: Node };

export type Expression = {
  ast_version: 1;
  tag_source: null;
  root: Node | null;
};
export function ConditionEditor({
  value,
  onChange,
  scope = "EFFECTIVE",
  libraryIds = [],
  label = "筛选条件",
  disabled = false,
  onError,
  predictionScope,
  modern = false,
}: {
  value: string;
  onChange: (s: string) => void;
  scope?: string;
  libraryIds?: string[];
  label?: string;
  disabled?: boolean;
  onError?: (e: unknown) => void;
  predictionScope?: PredictionScope;
  modern?: boolean;
}) {
  const [tree, setTree] = useState<Node | null>(null),
    [field, setField] = useState("canonical"),
    [q, setQ] = useState(""),
    [join, setJoin] = useState("AND"),
    [message, setMessage] = useState("");
  type Candidate = {
    candidate_id: string;
    display_label: string;
    match_count: number | null;
    canonical_value: string;
    insertion_predicate: { field: string; value: string };
  };
  const [candidates, setCandidates] = useState<Candidate[]>([]),
    [cursor, setCursor] = useState<string | null>(null),
    [allKnown, setAllKnown] = useState(false);
  const epoch = useRef(0);
  const normalizedValue = useRef<string | null>(null);
  useEffect(() => {
    if (normalizedValue.current !== value) {
      epoch.current++;
      setTree(null);
    }
    normalizedValue.current = null;
  }, [value]);
  useEffect(() => {
    epoch.current++;
    setCandidates([]);
    setCursor(null);
  }, [
    scope,
    JSON.stringify(libraryIds),
    JSON.stringify(predictionScope),
    modern,
    q,
    field,
    allKnown,
    disabled,
  ]);
  useEffect(
    () => () => {
      epoch.current++;
    },
    [],
  );
  const fail = (e: unknown) => {
    setMessage((e as Error).message);
    onError?.(e);
  };
  async function normalize(fromTree = false) {
    const ticket = ++epoch.current;
    try {
      const n = await request<{
        canonical_text: string;
        expression: Expression;
      }>("/api/query/normalize", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ...(fromTree
            ? { expression: { ast_version: 1, tag_source: null, root: tree } }
            : { text: value }),
          ...queryFields(
            scope,
            predictionScope || {
              selection: "ALL_ACTIVE",
              source_ids: [],
              support: "ANY",
            },
            modern,
          ),
        }),
      });
      if (ticket === epoch.current) {
        normalizedValue.current = n.canonical_text;
        onChange(n.canonical_text);
        setTree(n.expression.root);
        setMessage("条件已校验；应用后更新结果。");
      }
    } catch (e) {
      if (ticket === epoch.current) fail(e);
    }
  }
  async function suggest(next: string | null = null) {
    const ticket = ++epoch.current;
    try {
      const r = await request<{
        items: Candidate[];
        next_cursor: string | null;
      }>("/api/query/suggestions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          field,
          q,
          scope: allKnown ? "all_known" : "current_library",
          context: { library_ids: libraryIds },
          ...queryFields(
            scope,
            predictionScope || {
              selection: "ALL_ACTIVE",
              source_ids: [],
              support: "ANY",
            },
            modern,
          ),
          cursor: next,
        }),
      });
      if (ticket === epoch.current) {
        setCandidates((old) => (next ? [...old, ...r.items] : r.items));
        setCursor(r.next_cursor);
        setMessage(
          r.items.length
            ? "选择候选会修改草稿，点击应用才查询。"
            : "当前范围没有候选，可切换全部已知词汇。",
        );
      }
    } catch (e) {
      if (ticket === epoch.current) fail(e);
    }
  }
  return (
    <fieldset disabled={disabled} className="condition-editor">
      <legend>{label}</legend>
      <textarea
        aria-label={label}
        value={value}
        onChange={(e) => {
          epoch.current++;
          onChange(e.target.value);
          setTree(null);
        }}
        placeholder={'canonical:标签 AND NOT raw_tag:"其他标签"'}
      />
      <div className="toolbar">
        <button type="button" onClick={() => void normalize()}>
          校验并编辑结构
        </button>
        <button
          type="button"
          onClick={() => {
            epoch.current++;
            normalizedValue.current = null;
            onChange("");
            setTree(null);
          }}
        >
          清空条件
        </button>
      </div>
      {tree && (
        <>
          <TreeEditor
            node={tree}
            onChange={(n) => {
              epoch.current++;
              setTree(n);
            }}
          />
          <button type="button" onClick={() => void normalize(true)}>
            应用结构到条件草稿
          </button>
        </>
      )}
      <details>
        <summary
          onClick={(event) => {
            if (disabled) {
              event.preventDefault();
              return;
            }
            if (!candidates.length) void suggest();
          }}
        >
          浏览筛选候选
        </summary>
        <div className="toolbar">
          <select
            aria-label={`${label}候选字段`}
            value={field}
            onChange={(e) => setField(e.target.value)}
          >
            {[
              "canonical",
              "raw_tag",
              "character",
              "copyright",
              "artist",
              "user",
            ].map((v) => (
              <option key={v}>{v}</option>
            ))}
          </select>
          <input
            aria-label={`${label}候选搜索`}
            value={q}
            onChange={(e) => setQ(e.target.value)}
          />
          <select
            aria-label="候选连接方式"
            value={join}
            onChange={(e) => setJoin(e.target.value)}
          >
            {["AND", "OR", "NOT"].map((v) => (
              <option key={v}>{v}</option>
            ))}
          </select>
          <label>
            <input
              type="checkbox"
              checked={allKnown}
              onChange={(e) => setAllKnown(e.target.checked)}
            />
            全部已知词汇（可含零命中）
          </label>
          <button type="button" onClick={() => void suggest()}>
            刷新候选
          </button>
        </div>
        {candidates.map((c) => (
          <button
            type="button"
            key={c.candidate_id}
            onClick={() => {
              epoch.current++;
              normalizedValue.current = null;
              const atom =
                c.insertion_predicate.field +
                ":" +
                JSON.stringify(c.insertion_predicate.value);
              onChange(
                value.trim()
                  ? `(${value}) ${join === "NOT" ? "AND NOT" : join} (${atom})`
                  : (join === "NOT" ? "NOT " : "") + atom,
              );
              setTree(null);
            }}
          >
            {c.display_label} · {c.match_count ?? "未计数"}
          </button>
        ))}
        {cursor && (
          <button type="button" onClick={() => void suggest(cursor)}>
            更多候选
          </button>
        )}
      </details>
      {message && <p role="status">{message}</p>}
      <small>
        AND 同时满足，OR 任一满足，NOT 排除。尚未判定的图片不视为没有标签。
      </small>
    </fieldset>
  );
}
export function TreeEditor({
  node,
  onChange,
}: {
  node: Node;
  onChange: (n: Node) => void;
}) {
  if (node.kind === "not")
    return (
      <fieldset>
        <legend>NOT 整组</legend>
        <TreeEditor
          node={node.child}
          onChange={(child) => onChange({ ...node, child })}
        />
        <button type="button" onClick={() => onChange(node.child)}>
          移除 NOT
        </button>
      </fieldset>
    );
  if (node.kind === "group")
    return (
      <fieldset>
        <legend>条件组</legend>
        <select
          aria-label="条件组逻辑"
          value={node.op}
          onChange={(e) =>
            onChange({ ...node, op: e.target.value as "AND" | "OR" })
          }
        >
          <option>AND</option>
          <option>OR</option>
        </select>
        {node.children.map((child, i) => (
          <div key={i}>
            <TreeEditor
              node={child}
              onChange={(n) =>
                onChange({
                  ...node,
                  children: node.children.map((v, j) => (i === j ? n : v)),
                })
              }
            />
            <button
              type="button"
              onClick={() =>
                onChange({
                  ...node,
                  children: node.children.filter((_, j) => j !== i),
                })
              }
            >
              删除此条件
            </button>
          </div>
        ))}
        <button
          type="button"
          onClick={() =>
            onChange({
              ...node,
              children: [
                ...node.children,
                { kind: "predicate", field: "raw_tag", value: "" },
              ],
            })
          }
        >
          添加条件
        </button>
        <button
          type="button"
          onClick={() => onChange({ kind: "not", child: node })}
        >
          整组 NOT
        </button>
      </fieldset>
    );
  return (
    <div className="toolbar">
      <select
        aria-label="条件字段"
        value={node.field}
        onChange={(e) => onChange({ ...node, field: e.target.value })}
      >
        {[
          "canonical",
          "raw_tag",
          "character",
          "copyright",
          "artist",
          "user",
        ].map((f) => (
          <option key={f}>{f}</option>
        ))}
      </select>
      <input
        aria-label="条件值"
        value={node.value}
        onChange={(e) => onChange({ ...node, value: e.target.value })}
      />
      <button
        type="button"
        onClick={() =>
          onChange({
            kind: "group",
            op: "AND",
            children: [
              node,
              { kind: "predicate", field: "raw_tag", value: "" },
            ],
          })
        }
      >
        创建子组
      </button>
      <button
        type="button"
        onClick={() => onChange({ kind: "not", child: node })}
      >
        NOT
      </button>
    </div>
  );
}
