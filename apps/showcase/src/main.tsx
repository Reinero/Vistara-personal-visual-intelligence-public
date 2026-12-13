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
          <Brand />
          <nav>
            {pages.map((p, i) => (
              <a
                key={p}
                href={"#" + p}
                aria-current={page === p ? "page" : undefined}
              >
                {["产品概览", "交互体验", "工程实践"][i]}
              </a>
            ))}
          </nav>
          <div className="links">
            <a href={repo} target="_blank" rel="noreferrer">
              GitHub <ArrowUpRight />
            </a>
            <a
              className="btn compact"
              href={repo + "/releases"}
              target="_blank"
              rel="noreferrer"
            >
              <Download />
              下载 PVI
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
              本地优先的智能插画图库。用标签找回画面，让散落的角色再次相遇。
            </p>
            <div className="actions">
              <a
                className="btn primary"
                href="#demo"
                onClick={() => s.guide(true)}
              >
                <Play fill="currentColor" />
                开始体验
              </a>
              <a className="btn" href="#engineering">
                探索工程实践 <ArrowRight />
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
            <h2>从记得一点，到找到一组。</h2>
            {(
              [
                [
                  Tags,
                  "从画面线索开始",
                  "WD SwinV2 可独立打标，也可选装 PixAI。用已发布的标签组合检索，中文候选词帮你找到合适的表达。",
                ],
                [
                  ScanFace,
                  "把相似留给模型，把判断留给你",
                  "对照人脸与原图，确认候选归属。桌面端还可从已保存的人物组出发，指定参考脸扩充组员。",
                ],
                [
                  Layers,
                  "看见画面背后的图层",
                  "在正式客户端检查 PSD 图层，切换显隐、单独查看并调节预览不透明度。",
                ],
                [
                  ShieldCheck,
                  "让图库留在本机",
                  "本机运行视觉模型。外部 Agent 可通过授权的只读 MCP 入口查询图库。这里的演示仅操作合成样本。",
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
                  {i < 2 ? "动手体验" : "查看架构"} <ArrowUpRight />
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
            ? "内部预览 · 素材与证据待审"
            : "产品展览"}{" "}
          / 仅浏览器交互
        </span>
        <a href={repo + "/releases"}>
          Windows 11 x64 <ArrowUpRight />
        </a>
      </footer>
    </>
  );
}
createRoot(document.getElementById("root")!).render(<App />);
