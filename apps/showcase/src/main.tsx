import { useState, useEffect } from "react";
import { createRoot } from "react-dom/client";
import {
  Download,
  ArrowRight,
  ArrowUpRight,
  Play,
  ScanFace,
  Layers,
  Tags,
  ShieldCheck,
} from "lucide-react";
import { repo } from "./data";
import { Workspace, useStudio } from "./Workspace";
import { Engineering } from "./Engineering";
import "./style.css";
import {
  LanguageContext,
  languageHref,
  readLanguage,
  useLanguage,
  type Language,
} from "./language";

const pages = ["overview", "demo", "engineering"];
function route() {
  const h = location.hash.slice(1).split("/")[0];
  return pages.includes(h) ? h : "overview";
}
function Brand() {
  return (
    <a href="#overview" className="brand">
      <svg width="36" height="34" viewBox="0 0 40 36" aria-hidden="true">
        <path fill="#b19aff" d="M0 3h10l10 18L30 3h10L22 34h-5Z" />
        <path fill="#e6dcff" d="M14 3h12l-6 11Z" />
      </svg>
      Vistara
    </a>
  );
}
function App() {
  const [language, setLanguage] = useState(readLanguage);
  useEffect(() => {
    function restoreLanguage() {
      setLanguage(readLanguage());
    }
    window.addEventListener("popstate", restoreLanguage);
    return () => window.removeEventListener("popstate", restoreLanguage);
  }, []);
  useEffect(() => {
    document.documentElement.lang = language;
  }, [language]);
  return (
    <LanguageContext.Provider value={language}>
      <Showcase setLanguage={setLanguage} />
    </LanguageContext.Provider>
  );
}

function Showcase({
  setLanguage,
}: {
  setLanguage: (language: Language) => void;
}) {
  const { language, t } = useLanguage();
  const [page, setPage] = useState(route);
  const s = useStudio();
  useEffect(() => {
    function change() {
      setPage(route());
      window.scrollTo(0, 0);
      s.close();
      document.querySelector("main")?.focus();
    }
    window.addEventListener("hashchange", change);
    return () => window.removeEventListener("hashchange", change);
  }, []);
  const home = page === "overview";
  return (
    <>
      <header>
        <div className="bar">
          <div className="brand-group">
            <Brand />
            <div
              className="language-switch"
              role="group"
              aria-label={t("语言", "Language")}
            >
              {(["zh-CN", "en"] as const).map((option) => (
                <a
                  key={option}
                  href={languageHref(option)}
                  lang={option}
                  hrefLang={option}
                  aria-current={language === option ? "page" : undefined}
                  onClick={(event) => {
                    if (
                      event.metaKey ||
                      event.ctrlKey ||
                      event.shiftKey ||
                      event.altKey
                    )
                      return;
                    event.preventDefault();
                    if (language !== option) {
                      history.pushState(null, "", languageHref(option));
                      setLanguage(option);
                    }
                  }}
                >
                  {option === "en" ? "ENGLISH" : "中文"}
                </a>
              ))}
            </div>
          </div>
          <nav aria-label={t("主导航", "Main navigation")}>
            {pages.map((p, i) => (
              <a
                key={p}
                href={"#" + p}
                aria-current={page === p ? "page" : undefined}
              >
                {
                  [
                    t("产品概览", "Overview"),
                    t("交互体验", "Interactive Demo"),
                    t("工程实践", "Engineering"),
                  ][i]
                }
              </a>
            ))}
          </nav>
          <div className="links">
            <a href={repo} target="_blank" rel="noreferrer">
              GitHub <ArrowUpRight />
            </a>
            <a
              className="btn compact"
              href={repo + "/releases/download/v0.3.4/PVI-0.3.4-windows-x64-setup.exe"}
              target="_blank"
              rel="noreferrer"
            >
              <Download />
              {t("下载 PVI", "Download PVI")}
            </a>
          </div>
        </div>
      </header>
      <main tabIndex={-1} key={page}>
        {home && (
          <section className="hero">
            <div className="kicker">
              <i />
              PERSONAL VISUAL INTELLIGENCE
            </div>
            <h1>
              Your collection.
              <br className="mobile" /> <em>Beyond folders.</em>
            </h1>
            <p>
              {t(
                "本地优先的智能插画图库。用标签找回画面，让散落的角色再次相遇。",
                "A local-first library for illustrations. Find artwork by tag and bring illustrations of the same character together.",
              )}
            </p>
            <div className="actions">
              <a
                className="btn primary"
                href="#demo"
                onClick={() => s.guide(true)}
              >
                <Play fill="currentColor" />
                {t("开始体验", "Try the demo")}
              </a>
              <a className="btn" href="#engineering">
                {t("探索工程实践", "Explore the engineering")} <ArrowRight />
              </a>
            </div>
          </section>
        )}
        {page === "engineering" ? (
          <Engineering />
        ) : (
          <Workspace home={home} s={s} />
        )}
        {home && (
          <section className="story">
            <small>THE WORKFLOW</small>
            <h2>
              {t(
                "从记得一点，到找到一组。",
                "From a small clue to a whole collection.",
              )}
            </h2>
            {(
              [
                [
                  Tags,
                  t("从画面线索开始", "Start with a visual clue"),
                  t(
                    "WD SwinV2 可独立打标，也可选装 PixAI。用已发布的标签组合检索，中文候选词帮你找到合适的表达。",
                    "WD SwinV2 can tag images on its own or alongside optional PixAI. Combine published tags in search, with Chinese suggestions to help find the right terms.",
                  ),
                ],
                [
                  ScanFace,
                  t(
                    "把相似留给模型，把判断留给你",
                    "Review similar faces before grouping",
                  ),
                  t(
                    "对照人脸与原图，确认候选归属。桌面端还可从已保存的人物组出发，指定参考脸扩充组员。",
                    "Compare faces and source images before confirming a match. The desktop app can also find new candidates from reference faces in a saved group.",
                  ),
                ],
                [
                  Layers,
                  t("看见画面背后的图层", "Explore the layers behind an image"),
                  t(
                    "在正式客户端检查 PSD 图层，切换显隐、单独查看并调节预览不透明度。",
                    "Inspect PSD layers in the installed app. Toggle visibility, isolate a layer, and adjust its opacity in the preview.",
                  ),
                ],
                [
                  ShieldCheck,
                  t("让图库留在本机", "Keep the library on your device"),
                  t(
                    "本机运行视觉模型。外部 Agent 可通过授权的只读 MCP 入口查询图库。这里的演示仅操作合成样本。",
                    "Vision models run locally. External agents can query an authorized library through read-only MCP. This demo uses synthetic samples.",
                  ),
                ],
              ] as const
            ).map(([Icon, title, copy], i) => (
              <article key={i}>
                <Icon />
                <h3>{title}</h3>
                <p>{copy}</p>
                <a
                  href={
                    i < 2
                      ? "#demo"
                      : i === 2
                        ? "#engineering/psd"
                        : "#engineering/mcp"
                  }
                  onClick={() => {
                    if (i < 2) s.switchView(i ? "people" : "all");
                  }}
                >
                  {i < 2
                    ? t("动手体验", "Try it")
                    : t("查看架构", "View architecture")}{" "}
                  <ArrowUpRight />
                </a>
              </article>
            ))}
          </section>
        )}
      </main>
      <footer>
        <Brand />
        <span>
          {import.meta.env.MODE === "internal"
            ? t(
                "内部预览 · 素材与证据待审",
                "Internal preview · Assets and evidence pending review",
              )
            : t("产品展览", "Product Showcase")}{" "}
          {t("/ 仅浏览器交互", "/ Browser-only demo")}
        </span>
        <a href={repo + "/releases/tag/v0.3.4"}>
          v0.3.4 Stable · Windows 11 x64 <ArrowUpRight />
        </a>
      </footer>
    </>
  );
}
createRoot(document.getElementById("root")!).render(<App />);
