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

const views = [
  ["all", "全部图片", Images],
  ["favorites", "我的收藏", Heart],
  ["people", "人物整理", ScanFace],
] as const;
const labels = Array.from(new Set(items.flatMap((i) => i.tags)));
const targetImage = items.find(
  (i) => !i.group && ["人物", "白发", "奇幻"].every((t) => i.tags.includes(t)),
)!;
const steps = [
  "点击「白发」与「奇幻」，找到同时符合两个标签的插画。",
  "打开 " + targetImage.title + "，查看标签来源并收藏这张图。",
  "进入「人物整理」，对照 " + targetImage.title + " 与 A 组，再确认归组。",
  "已完成找图、收藏和归组。试试撤销，或了解人物扫描如何加速。",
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
    [message, say] = useState("");
  useEffect(() => {
    if (!message) return;
    const t = setTimeout(() => say(""), 2400);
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
    say("");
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
    say("已重置演示");
  }
  function confirm() {
    const next = assign(frame);
    if (next === frame) return;
    setStack([...stack, frame]);
    setFrame(next);
    say("已归入 " + frame.target + " 组");
  }
  function undo() {
    if (stack.length) {
      setFrame(stack.at(-1)!);
      setStack(stack.slice(0, -1));
      say("已撤销归组");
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
      else say("请先撤销已有归组，再选择 A 组");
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
  return (
    <button className="picture" onClick={() => s.open(i)} aria-label={i.title}>
      <img src={url(i)} alt={i.zh} />
      <span>{i.title}</span>
      {s.favorites.includes(i.id) && (
        <Heart className="saved" fill="currentColor" />
      )}
    </button>
  );
}
function Detail({ i, s }: { i: Asset; s: Studio }) {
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
      aria-label="图片详情"
      ref={ref}
      onCancel={s.close}
      onClick={(e) => {
        if (e.target === ref.current) s.close();
      }}
    >
      <div className="detail">
        <img src={url(i)} alt={i.zh} />
        <section>
          <button className="close" aria-label="关闭详情" onClick={s.close}>
            <X />
          </button>
          <small>SYNTHETIC FIXTURE</small>
          <h2>{i.title}</h2>
          <p>{i.zh} · 合成插画</p>
          <div className="chips">
            {i.tags.map((t) => (
              <span key={t}>{t}</span>
            ))}
          </div>
          <p>
            标签来源 人工示例
            <br />
            未运行 WD 或 PixAI，无模型分数。
          </p>
          {i.tags.includes("人物") && (
            <p>
              人物整理{" "}
              {s.frame.groups[i.id] ? s.frame.groups[i.id] + " 组" : "待确认"}
            </p>
          )}
          <button className="btn primary" onClick={() => s.fav(i.id)}>
            <Heart fill={saved ? "currentColor" : "none"} />
            {saved ? "取消收藏" : "加入收藏"}
          </button>
          <p>
            <a href={url(i)} target="_blank" rel="noreferrer">
              查看完整样本 <ArrowUpRight />
            </a>
          </p>
          <p className="tiny">
            AI 生成 ·
            {import.meta.env.MODE === "internal" ? "再分发待审" : "已审示例"}
          </p>
        </section>
      </div>
    </dialog>
  );
}
function People({ s }: { s: Studio }) {
  const { frame: f, setFrame } = s;
  const members = (g: string) => items.filter((i) => f.groups[i.id] === g);
  const pending = members(""),
    current = pending.find((i) => i.id === f.candidate);
  return (
    <div className="people">
      <div className="row">
        <h2>整理新人</h2>
        <span>合成人物组 · 单图单脸示意</span>
      </div>
      <div className="distribution" aria-label="人物分布示意">
        {names.map((n) => (
          <button
            key={n}
            aria-label={"查看 " + n + " 组"}
            aria-pressed={f.target === n}
            onClick={() => setFrame({ ...f, target: n })}
          >
            <span>
              {n} 组 · {members(n).length}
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
          <h3>待确认 · {pending.length}</h3>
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
          {current ? <Picture i={current} s={s} /> : <p>全部已整理</p>}
        </section>
        <section>
          <h3>对照目标 · {f.target} 组</h3>
          <p className="instructions">选择上方人物组，点击图片查看全图。</p>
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
            f.target +
            " 组 · " +
            members(f.target).length +
            " → " +
            (members(f.target).length + 1) +
            " 张"
          : "已处理所有候选"}{" "}
        点击图片可查看原图
      </p>
      <div className="actions">
        <button className="btn primary" disabled={!current} onClick={s.confirm}>
          <Check />
          确认归组
        </button>
        <button className="btn" disabled={!s.stack.length} onClick={s.undo}>
          <Undo2 />
          撤销归组
        </button>
        <a href="#engineering">
          人物扫描实测 <ArrowUpRight />
        </a>
      </div>
    </div>
  );
}
export function Workspace({ home, s }: { home: boolean; s: Studio }) {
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
              <h1>体验图库</h1>
            </div>
            <div className="chips">
              <button aria-pressed={s.guided} onClick={() => s.guide(true)}>
                <Route />
                引导体验
              </button>
              <button aria-pressed={!s.guided} onClick={() => s.guide(false)}>
                <Compass />
                自由探索
              </button>
            </div>
          </div>
          {s.guided && (
            <div className="guide" role="status">
              <strong>{s.step + 1} / 4</strong>
              {steps[s.step]}
              {s.step === 3 ? (
                <a href="#engineering">查看实测 ↗</a>
              ) : (
                <button onClick={s.hint}>
                  {["清空筛选", "打开目标图", "对照候选"][s.step]}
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
            aria-label="切换侧栏"
            aria-pressed={collapsed}
            onClick={() => collapse(!collapsed)}
          >
            <PanelLeft />
          </button>
          <b>
            Vistara <span>/</span> 图库
          </b>
          <label>
            <Search />
            <input
              aria-label="搜索图库"
              value={s.query}
              placeholder="搜索标题或标签…"
              onChange={(e) => {
                if (s.view === "people") s.switchView("all");
                s.setQuery(e.target.value);
              }}
            />
            {s.query && (
              <button aria-label="清空搜索" onClick={() => s.setQuery("")}>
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
            aria-label="重置演示"
          >
            <RotateCcw />
            <span>重置演示</span>
          </button>
        </div>
        <div className="body">
          <aside>
            <div className="caption">资料库</div>
            {views.map(([id, name, Icon]) => (
              <button
                key={id}
                aria-pressed={s.view === id}
                onClick={() => s.switchView(id)}
              >
                <Icon />
                {name}
                <span>
                  {id === "all"
                    ? items.length
                    : id === "favorites"
                      ? s.favorites.length
                      : Object.values(s.frame.groups).filter((g) => !g).length}
                </span>
              </button>
            ))}
            <div className="caption">标签</div>
            {labels.map((t, i) => (
              <button
                className="sideTag"
                key={t}
                aria-pressed={s.tags.includes(t)}
                onClick={() => s.tag(t)}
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
                {t}
              </button>
            ))}
          </aside>
          <div className="canvas">
            <div className="row info">
              <span className="badge">
                <i />
                合成样本 · 浏览器交互
              </span>
              <span role="status">{s.message}</span>
            </div>
            {s.view === "people" ? (
              <People s={s} />
            ) : (
              <>
                <div className="row tools">
                  <h2>
                    {s.view === "all" ? "全部图片" : "我的收藏"}{" "}
                    <span aria-live="polite">{list.length}</span>
                  </h2>
                  <div className="chips">
                    <button
                      aria-pressed={!s.tags.length && !s.query}
                      onClick={s.clear}
                    >
                      {s.tags.length || s.query ? "清空" : "全部"}
                    </button>
                    {labels.map((t) => (
                      <button
                        key={t}
                        onClick={() => s.tag(t)}
                        aria-pressed={s.tags.includes(t)}
                      >
                        {t}
                      </button>
                    ))}
                  </div>
                  <button
                    className="density"
                    aria-label="切换网格密度"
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
                        ? "还没有收藏"
                        : "没有符合条件的图片"}
                    </h3>
                    <button className="btn" onClick={() => s.switchView("all")}>
                      返回全部图片
                    </button>
                  </div>
                )}
              </>
            )}
          </div>
        </div>
      </div>
      <p className="fine">
        {items.length} 张合成插画 · 标签和人物组为人工示例 ·
        不读取本地文件或运行模型 · 刷新清空本次操作
      </p>
      {s.detail && <Detail i={s.detail} s={s} />}
    </section>
  );
}
