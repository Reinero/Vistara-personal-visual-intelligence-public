import {
  allSources,
  queryFields,
  useSourceState,
} from "../../shared/SourceScope";

export type GalleryTag = {
  label: string;
  mode: "name" | "raw";
  choice?: GalleryConcept;
  rangeLabel: string;
  projectionId: string;
  sourceSetId: string;
  sourceNames: Record<string, string>;
};

export type GalleryConcept = {
  concept_id: string;
  slug: string;
  display_name: string;
};

type SearchMode = "auto" | "name" | "raw";

export const emptyGalleryTagDraft = () => ({
  input: "",
  range: "any",
  searchMode: "auto" as SearchMode,
});
export type GalleryTagDraft = ReturnType<typeof emptyGalleryTagDraft>;

export type GalleryTagApplication = {
  text: string;
  fields: ReturnType<typeof queryFields>;
  tag: GalleryTag | null;
};

export function GalleryTagSearch({
  source,
  applied,
  draft,
  onDraft,
  apply,
}: {
  source: ReturnType<typeof useSourceState>;
  applied: GalleryTag | null;
  draft: GalleryTagDraft;
  onDraft: (draft: GalleryTagDraft) => void;
  apply: (query: GalleryTagApplication) => void;
}) {
  const { input, range, searchMode } = draft;
  const withinLimit = [...input].length <= 512;
  const state = source.state;
  const ids = state?.members.map((member) => member.source_id) ?? [];
  const available = (value: string) =>
    value === "any" ||
    (value === "all" && ids.length >= 2) ||
    ids.includes(value);
  const ready =
    source.ready &&
    source.modern &&
    state?.valid &&
    Boolean(state.projection_id && state.active_source_set_id && ids.length);
  const name = (id: string) => source.names[id] ?? id;
  const anyLabel = "任一活动来源";
  const allLabel = "全部所选来源都命中";

  const mode =
    searchMode === "auto"
      ? /\p{Script=Han}/u.test(input)
        ? "name"
        : "raw"
      : searchMode;

  function search(value: string, choice?: GalleryConcept) {
    const label = input;
    if (
      !ready ||
      !state?.projection_id ||
      !state.active_source_set_id ||
      !available(value) ||
      !withinLimit ||
      !label
    )
      return;
    const both = value === "all";
    const valueText = (mode === "name" ? label.trim() : label).normalize("NFC");
    apply({
      text: choice
        ? `canonical:${JSON.stringify(choice.slug)}`
        : `${mode === "name" ? "tag" : "raw_tag"}:${JSON.stringify(valueText)}`,
      fields: queryFields(
        both ? "PREDICTED" : "EFFECTIVE",
        value === "any"
          ? allSources()
          : {
              selection: "FIXED_SOURCES",
              source_ids: both ? ids : [value],
              support: both ? "ALL" : "ANY",
            },
        true,
      ),
      tag: {
        label,
        mode,
        choice,
        rangeLabel:
          value === "any" ? anyLabel : both ? allLabel : `仅 ${name(value)}`,
        projectionId: state.projection_id,
        sourceSetId: state.active_source_set_id,
        sourceNames: Object.fromEntries(ids.map((id) => [id, name(id)])),
      },
    });
  }

  return (
    <form
      className="toolbar gallery-tag-search"
      aria-label="按标签搜图"
      onSubmit={(event) => {
        event.preventDefault();
        search(range);
      }}
    >
      <input
        aria-label="标签名"
        placeholder="输入标签名"
        value={input}
        onChange={(event) => onDraft({ ...draft, input: event.target.value })}
        onKeyDown={(event) => {
          if (
            event.key === "Enter" &&
            (event.nativeEvent.isComposing || event.keyCode === 229)
          )
            event.preventDefault();
        }}
      />
      <select
        aria-label="标签模型范围"
        value={range}
        disabled={!ready}
        onChange={(event) => {
          const value = event.target.value;
          onDraft({ ...draft, range: value });
          if (applied?.label === input && applied.mode === mode)
            search(value, applied.choice);
        }}
      >
        {!available(range) && (
          <option value={range} disabled>
            上次选择的范围已不可用
          </option>
        )}
        <option value="any">{anyLabel}</option>
        {ids.map((id) => (
          <option key={id} value={id}>
            仅 {name(id)}
          </option>
        ))}
        {ids.length >= 2 && <option value="all">{allLabel}</option>}
      </select>
      <select
        aria-label="标签搜索方式"
        value={searchMode}
        onChange={(event) =>
          onDraft({ ...draft, searchMode: event.target.value as SearchMode })
        }
      >
        <option value="auto">自动识别</option>
        <option value="name">名称或别名</option>
        <option value="raw">原始标签</option>
      </select>
      <button
        type="submit"
        disabled={!ready || !available(range) || !input || !withinLimit}
      >
        搜图
      </button>
      {!withinLimit && <small role="alert">标签名最多 512 个字符</small>}
      {applied && (
        <button
          type="button"
          onClick={() => {
            onDraft(emptyGalleryTagDraft());
            apply({
              text: "",
              fields: queryFields("EFFECTIVE", allSources(), false),
              tag: null,
            });
          }}
        >
          清除标签搜索
        </button>
      )}
      {!source.loading && !source.ready && source.error ? (
        <>
          <small role="alert">模型来源读取失败</small>
          <button type="button" onClick={source.refresh}>
            重读模型来源
          </button>
        </>
      ) : (
        !ready && (
          <small>
            {source.loading
              ? "正在读取模型来源…"
              : "当前没有可搜索的已发布模型来源"}
          </small>
        )
      )}
    </form>
  );
}

export function GalleryTagBadges({
  evidence,
  tag,
  conceptId,
}: {
  evidence: GalleryTagEvidence[] | undefined;
  tag: GalleryTag;
  conceptId?: string;
}) {
  const label = tag.label.normalize("NFC");
  const ids = new Set(
    evidence?.flatMap((item) =>
      item.origin === "MODEL" &&
      item.source_id &&
      (tag.mode === "name"
        ? conceptId && item.concept_id === conceptId
        : item.raw_tag?.normalize("NFC") === label)
        ? [item.source_id]
        : [],
    ),
  );
  if (!ids.size) return null;
  return (
    <span className="gallery-models" aria-label="支持此标签的模型">
      {Object.entries(tag.sourceNames)
        .filter(([id]) => ids.has(id))
        .map(([id, name]) => (
          <small className="gallery-model" key={id}>
            {name}
          </small>
        ))}
    </span>
  );
}

export type GalleryTagEvidence = {
  origin: string;
  source_id?: string;
  raw_tag?: string;
  concept_id?: string | null;
};
