import { useState, useRef, useEffect } from "react";
import {
  Heart,
  Images,
  ScanFace,
  Search,
  X,
  RotateCcw,
  LayoutGrid,
  Grid3X3,
  Compass,
  Route,
  Check,
  Undo2,
  ChevronRight,
  ArrowUpRight,
  PanelLeft,
  Tag,
} from "lucide-react";
import {
  initial,
  search,
  assign,
  names,
  type Frame,
  type Asset,
} from "./model";
import { items, url } from "./data";
import { tagLabel, useLanguage } from "./language";

const views = [
  ["all", "全部图片", "All images", Images],
  ["favorites", "我的收藏", "Favorites", Heart],
  ["people", "人物整理", "Character groups", ScanFace],
] as const;
const labels = Array.from(new Set(items.flatMap((i) => i.tags)));
const targetImage = items.find(
  (i) => !i.group && ["人物", "白发", "奇幻"].every((t) => i.tags.includes(t)),
)!;
const steps = (t: ReturnType<typeof useLanguage>["t"]) => [
  t(
    "点击「白发」与「奇幻」，找到同时符合两个标签的插画。",
    "Select “White hair” and “Fantasy” to find illustrations with both tags.",
  ),
  t(
    `打开 ${targetImage.title}，查看标签来源并收藏这张图。`,
    `Open ${targetImage.title}, check the tag source, and add it to Favorites.`,
  ),
  t(
    `进入「人物整理」，对照 ${targetImage.title} 与 A 组，再确认归组。`,
    `Open Character groups, compare ${targetImage.title} with Group A, and confirm the assignment.`,
  ),
  t(
    "已完成找图、收藏和归组。试试撤销，或了解人物扫描如何加速。",
    "You found, saved, and grouped an image. Try undoing the assignment or explore the face-scanning benchmark.",
  ),
];
export function useStudio() {
  const [view, setView] = useState("all"),
    [tags, setTags] = useState<string[]>([]),
    [query, setQuery] = useState(""),
    [favorites, setFav] = useState<string[]>([]),
    [detail, open] = useState<Asset>(),
    [frame, setFrame] = useState(() => initial(items)),
    [stack, setStack] = useState<Frame[]>([]),
    [dense, grid] = useState(false),
    [guided, guide] = useState(false),
    [message, say] = useState<readonly [string, string]>();
  useEffect(() => {
    if (!message) return;
    const t = setTimeout(() => say(undefined), 2400);
    return () => clearTimeout(t);
  }, [message]);
  const toggle = (a: string[], t: string) =>
    a.includes(t) ? a.filter((k) => k !== t) : [...a, t];
  function clear() {
    setTags([]);
    setQuery("");
  }
  function switchView(v: string) {
    setView(v);
    clear();
    say(undefined);
  }
  function tag(t: string) {
    if (view === "people") switchView("all");
    setTags((a) => toggle(a, t));
  }
  function reset() {
    switchView("all");
    setFav([]);
    setFrame(initial(items));
    setStack([]);
    open(undefined);
    grid(false);
    guide(false);
    say(["已重置演示", "Demo reset"]);
  }
  function confirm() {
    const next = assign(frame);
    if (next === frame) return;
    setStack([...stack, frame]);
    setFrame(next);
    say([`已归入 ${frame.target} 组`, `Assigned to Group ${frame.target}`]);
  }
  function undo() {
    if (stack.length) {
      setFrame(stack.at(-1)!);
      setStack(stack.slice(0, -1));
      say(["已撤销归组", "Assignment undone"]);
    }
  }
  const step =
    frame.groups[targetImage.id] === "A" && favorites.includes(targetImage.id)
      ? 3
      : favorites.includes(targetImage.id)
        ? 2
        : tags.includes("白发") &&
            tags.includes("奇幻") &&
            view === "all" &&
            search(items, tags, query).some((i) => i.id === targetImage.id)
          ? 1
          : 0;
  function hint() {
    if (step === 0) switchView("all");
    if (step === 1) open(items.find((i) => i.id === targetImage.id));
    if (step === 2) {
      switchView("people");
      if (!frame.groups[targetImage.id])
        setFrame({ ...frame, candidate: targetImage.id, target: "A" });
      else
        say([
          "请先撤销已有归组，再选择 A 组",
          "Undo the current assignment before choosing Group A",
        ]);
    }
  }
  return {
    tags,
    tag,
    query,
    setQuery,
    view,
    switchView,
    clear,
    favorites,
    fav: (id: string) => setFav(toggle(favorites, id)),
    detail,
    open,
    close: () => open(undefined),
    frame,
    setFrame,
    stack,
    confirm,
    undo,
    reset,
    dense,
    grid,
    guided,
    guide,
    step,
    hint,
    message,
  };
}
type Studio = ReturnType<typeof useStudio>;
function Picture({ i, s }: { i: Asset; s: Studio }) {
  const { t } = useLanguage();
  return (
    <button className="picture" onClick={() => s.open(i)} aria-label={i.title}>
      <img src={url(i)} alt={t(i.zh, i.title)} />
      <span>{i.title}</span>
      {s.favorites.includes(i.id) && (
        <Heart className="saved" fill="currentColor" />
      )}
    </button>
  );
}
function Detail({ i, s }: { i: Asset; s: Studio }) {
  const { t } = useLanguage();
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const d = ref.current!,
      trigger = document.activeElement as HTMLElement;
    d.showModal();
    return () => {
      d.close();
      if (trigger.isConnected) trigger.focus();
      else document.querySelector<HTMLElement>(".work")?.focus();
    };
  }, []);
  const saved = s.favorites.includes(i.id);
  return (
    <dialog
      aria-label={t("图片详情", "Image details")}
      ref={ref}
      onCancel={s.close}
      onClick={(e) => {
        if (e.target === ref.current) s.close();
      }}
    >
      <div className="detail">
        <img src={url(i)} alt={t(i.zh, i.title)} />
        <section>
          <button
            className="close"
            aria-label={t("关闭详情", "Close details")}
            onClick={s.close}
          >
            <X />
          </button>
          <small>SYNTHETIC FIXTURE</small>
          <h2>{i.title}</h2>
          <p>
            {t(i.zh, i.title)} · {t("合成插画", "Synthetic illustration")}
          </p>
          <div className="chips">
            {i.tags.map((label) => (
              <span key={label}>{t(label, tagLabel(label))}</span>
            ))}
          </div>
          <p>
            {t("标签来源 人工示例", "Tag source: hand-assigned examples")}
            <br />
            {t(
              "未运行 WD 或 PixAI，无模型分数。",
              "The demo runs neither WD nor PixAI and shows no model scores.",
            )}
          </p>
          {i.tags.includes("人物") && (
            <p>
              {t("人物整理", "Character grouping")}{" "}
              {s.frame.groups[i.id]
                ? t(
                    s.frame.groups[i.id] + " 组",
                    "Group " + s.frame.groups[i.id],
                  )
                : t("待确认", "Pending review")}
            </p>
          )}
          <button className="btn primary" onClick={() => s.fav(i.id)}>
            <Heart fill={saved ? "currentColor" : "none"} />
            {saved
              ? t("取消收藏", "Remove from Favorites")
              : t("加入收藏", "Add to Favorites")}
          </button>
          <p>
            <a href={url(i)} target="_blank" rel="noreferrer">
              {t("查看完整样本", "View full image")} <ArrowUpRight />
            </a>
          </p>
          <p className="tiny">
            {t("AI 生成 ·", "AI-generated ·")}
            {import.meta.env.MODE === "internal"
              ? t("再分发待审", "Redistribution pending review")
              : t("已审示例", "Reviewed sample")}
          </p>
        </section>
      </div>
    </dialog>
  );
}
function People({ s }: { s: Studio }) {
  const { t } = useLanguage();
  const group = (name: string) => t(name + " 组", "Group " + name);
  const { frame: f, setFrame } = s;
  const members = (g: string) => items.filter((i) => f.groups[i.id] === g);
  const pending = members(""),
    current = pending.find((i) => i.id === f.candidate);
  return (
    <div className="people">
      <div className="row">
        <h2>{t("整理新人", "Review new candidates")}</h2>
        <span>
          {t(
            "合成人物组 · 单图单脸示意",
            "Synthetic groups · One face per example image",
          )}
        </span>
      </div>
      <div
        className="distribution"
        aria-label={t("人物分布示意", "Example character groups")}
      >
        {names.map((n) => (
          <button
            key={n}
            aria-label={t("查看 " + n + " 组", "View Group " + n)}
            aria-pressed={f.target === n}
            onClick={() => setFrame({ ...f, target: n })}
          >
            <span>
              {group(n)} · {members(n).length}
            </span>
            <div>
              {members(n).map((i) => (
                <img key={i.id} src={url(i)} alt={i.title} />
              ))}
            </div>
          </button>
        ))}
      </div>
      <div className="compare">
        <section>
          <h3>
            {t("待确认 · ", "Pending review · ")}
            {pending.length}
          </h3>
          <div className="chips">
            {pending.map((i) => (
              <button
                key={i.id}
                aria-pressed={current === i}
                onClick={() => setFrame({ ...f, candidate: i.id })}
              >
                {i.title}
              </button>
            ))}
          </div>
          {current ? (
            <Picture i={current} s={s} />
          ) : (
            <p>{t("全部已整理", "All candidates reviewed")}</p>
          )}
        </section>
        <section>
          <h3>
            {t("对照目标 · ", "Compare with ")}
            {group(f.target)}
          </h3>
          <p className="instructions">
            {t(
              "选择上方人物组，点击图片查看全图。",
              "Select a group above. Click an image to view it in full.",
            )}
          </p>
          <div className="members">
            {members(f.target).map((i) => (
              <Picture key={i.id} i={i} s={s} />
            ))}
          </div>
        </section>
      </div>
      <p>
        {current
          ? current.title +
            " → " +
            group(f.target) +
            " · " +
            members(f.target).length +
            " → " +
            (members(f.target).length + 1) +
            t(" 张", " images")
          : t("已处理所有候选", "All candidates reviewed")}{" "}
        {t("点击图片可查看原图", "Click an image to view the full sample.")}
      </p>
      <div className="actions">
        <button className="btn primary" disabled={!current} onClick={s.confirm}>
          <Check />
          {t("确认归组", "Confirm assignment")}
        </button>
        <button className="btn" disabled={!s.stack.length} onClick={s.undo}>
          <Undo2 />
          {t("撤销归组", "Undo assignment")}
        </button>
        <a href="#engineering">
          {t("人物扫描实测", "Face-scanning benchmark")} <ArrowUpRight />
        </a>
      </div>
    </div>
  );
}
export function Workspace({ home, s }: { home: boolean; s: Studio }) {
  const { t } = useLanguage();
  const list = search(
    items.filter((i) => s.view !== "favorites" || s.favorites.includes(i.id)),
    s.tags,
    s.query,
  );
  const [collapsed, collapse] = useState(false);
  return (
    <section className={home ? "showroom" : "demo"}>
      {!home && (
        <>
          <div className="row heading">
            <div>
              <small>INTERACTIVE DEMO</small>
              <h1>{t("体验图库", "Explore the library")}</h1>
            </div>
            <div className="chips">
              <button aria-pressed={s.guided} onClick={() => s.guide(true)}>
                <Route />
                {t("引导体验", "Guided tour")}
              </button>
              <button aria-pressed={!s.guided} onClick={() => s.guide(false)}>
                <Compass />
                {t("自由探索", "Free explore")}
              </button>
            </div>
          </div>
          {s.guided && (
            <div className="guide" role="status">
              <strong>{s.step + 1} / 4</strong>
              {steps(t)[s.step]}
              {s.step === 3 ? (
                <a href="#engineering">{t("查看实测 ↗", "View benchmark ↗")}</a>
              ) : (
                <button onClick={s.hint}>
                  {
                    [
                      t("清空筛选", "Clear filters"),
                      t("打开目标图", "Open target image"),
                      t("对照候选", "Compare candidate"),
                    ][s.step]
                  }
                  <ChevronRight />
                </button>
              )}
            </div>
          )}
        </>
      )}
      <div className={"work " + (collapsed ? "collapsed" : "")} tabIndex={-1}>
        <div className="toolbar">
          <div className="traffic" aria-hidden="true">
            <i />
            <i />
            <i />
          </div>
          <button
            className="paneltoggle"
            aria-label={t("切换侧栏", "Toggle sidebar")}
            aria-pressed={collapsed}
            onClick={() => collapse(!collapsed)}
          >
            <PanelLeft />
          </button>
          <b>
            Vistara <span>/</span> {t("图库", "Library")}
          </b>
          <label>
            <Search />
            <input
              aria-label={t("搜索图库", "Search library")}
              value={s.query}
              placeholder={t("搜索标题或标签…", "Search by title or tag…")}
              onChange={(e) => {
                if (s.view === "people") s.switchView("all");
                s.setQuery(e.target.value);
              }}
            />
            {s.query && (
              <button
                aria-label={t("清空搜索", "Clear search")}
                onClick={() => s.setQuery("")}
              >
                <X />
              </button>
            )}
          </label>
          <button
            className="reset"
            onClick={() => {
              s.reset();
              collapse(false);
            }}
            aria-label={t("重置演示", "Reset demo")}
          >
            <RotateCcw />
            <span>{t("重置演示", "Reset demo")}</span>
          </button>
        </div>
        <div className="body">
          <aside>
            <div className="caption">{t("资料库", "Library")}</div>
            {views.map(([id, name, english, Icon]) => (
              <button
                key={id}
                aria-pressed={s.view === id}
                onClick={() => s.switchView(id)}
              >
                <Icon />
                {t(name, english)}
                <span>
                  {id === "all"
                    ? items.length
                    : id === "favorites"
                      ? s.favorites.length
                      : Object.values(s.frame.groups).filter((g) => !g).length}
                </span>
              </button>
            ))}
            <div className="caption">{t("标签", "Tags")}</div>
            {labels.map((label, i) => (
              <button
                className="sideTag"
                key={label}
                aria-pressed={s.tags.includes(label)}
                onClick={() => s.tag(label)}
              >
                <i
                  style={{
                    background: [
                      "#c5adff",
                      "#87bbff",
                      "#f8abac",
                      "#f6cc81",
                      "#86d6be",
                    ][i],
                  }}
                />
                {t(label, tagLabel(label))}
              </button>
            ))}
          </aside>
          <div className="canvas">
            <div className="row info">
              <span className="badge">
                <i />
                {t(
                  "合成样本 · 浏览器交互",
                  "Synthetic samples · Browser-only demo",
                )}
              </span>
              <span role="status">{s.message && t(...s.message)}</span>
            </div>
            {s.view === "people" ? (
              <People s={s} />
            ) : (
              <>
                <div className="row tools">
                  <h2>
                    {s.view === "all"
                      ? t("全部图片", "All images")
                      : t("我的收藏", "Favorites")}{" "}
                    <span aria-live="polite">{list.length}</span>
                  </h2>
                  <div className="chips">
                    <button
                      aria-pressed={!s.tags.length && !s.query}
                      onClick={s.clear}
                    >
                      {s.tags.length || s.query
                        ? t("清空", "Clear")
                        : t("全部", "All")}
                    </button>
                    {labels.map((label) => (
                      <button
                        key={label}
                        onClick={() => s.tag(label)}
                        aria-pressed={s.tags.includes(label)}
                      >
                        {t(label, tagLabel(label))}
                      </button>
                    ))}
                  </div>
                  <button
                    className="density"
                    aria-label={t("切换网格密度", "Toggle grid density")}
                    aria-pressed={s.dense}
                    onClick={() => s.grid(!s.dense)}
                  >
                    {s.dense ? <Grid3X3 /> : <LayoutGrid />}
                  </button>
                </div>
                {list.length ? (
                  <div className={"gallery " + (s.dense ? "dense" : "")}>
                    {list.map((i) => (
                      <Picture key={i.id} i={i} s={s} />
                    ))}
                  </div>
                ) : (
                  <div className="empty">
                    <Tag />
                    <h3>
                      {s.view === "favorites" && !s.favorites.length
                        ? t("还没有收藏", "No favorites yet")
                        : t("没有符合条件的图片", "No matching images")}
                    </h3>
                    <button className="btn" onClick={() => s.switchView("all")}>
                      {t("返回全部图片", "Back to all images")}
                    </button>
                  </div>
                )}
              </>
            )}
          </div>
        </div>
      </div>
      <p className="fine">
        {items.length}
        {t(
          " 张合成插画 · 标签和人物组为人工示例 · 不读取本地文件或运行模型 · 刷新清空本次操作",
          " synthetic illustrations · Example tags and groups · No local files or model inference · Refresh clears this session",
        )}
      </p>
      {s.detail && <Detail i={s.detail} s={s} />}
    </section>
  );
}
