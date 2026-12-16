import { useLanguage } from "./language";
import { englishCase } from "./engineering-English";
import { useState, useEffect } from "react";
import { ArrowUpRight, ArrowDown, ArrowUp } from "lucide-react";
import { cases, code } from "./data";
const layers = (t: ReturnType<typeof useLanguage>["t"]) => [
  [
    t("资产接入", "Asset ingestion"),
    t(
      "接收入库作业，跟踪图片进入图库的过程。",
      "Accept ingestion jobs and track each image as it enters the library.",
    ),
    "pvi_core/workflows/ingest.py",
  ],
  [
    t("视觉认知", "Vision processing"),
    t(
      "检测人脸并提取 CCIP 特征，供后续聚类使用。",
      "Detect faces and extract CCIP features for clustering.",
    ),
    "pvi_core/people/infer.py",
  ],
  [
    t("任务编排", "Job orchestration"),
    t(
      "按冻结配方调度打标，在检查点记录可恢复的进度。",
      "Schedule tagging with fixed recipes and record resumable progress at checkpoints.",
    ),
    "pvi_core/workflows/tagging.py",
  ],
  [
    t("数据与索引", "Data and indexes"),
    t(
      "保存和复用人物检测回执，减少重复处理。",
      "Store and reuse face-detection receipts to avoid repeating work.",
    ),
    "pvi_core/people/receipts.py",
  ],
  [
    t("服务接口", "Service API"),
    t(
      "接收参考人脸、检索扩充候选，确认时校验目标。",
      "Accept reference faces, retrieve candidates, and verify the target group when confirming.",
    ),
    "services/api/people_expansion.py",
  ],
  [
    t("应用交互", "App interface"),
    t(
      "呈现扩充候选，允许用户比较人脸并决定归属。",
      "Present candidates so users can compare faces and decide where each belongs.",
    ),
    "apps/client/js/pvi_people_expansion.js",
  ],
  [
    t("PSD 预览", "PSD preview"),
    t(
      "将图层显隐、独显、不透明度与视口交给预览渲染器。",
      "Pass layer visibility, isolation, opacity, and viewport to the preview renderer.",
    ),
    "services/api/psd_preview.py",
  ],
  [
    t("外部 MCP", "External MCP"),
    t(
      "授权的外部服务以只读模式创建，不开放内部写操作。",
      "An authorized external service runs in read-only mode and does not expose internal write operations.",
    ),
    "services/agent/external_mcp.py",
  ],
];
export function Engineering() {
  const { language, t } = useLanguage();
  const localized = language === "en" ? cases.map(englishCase) : cases;
  const architecture = layers(t);
  const [index, choose] = useState(0),
    [metric, setMetric] = useState(0),
    [layer, setLayer] = useState(1);
  useEffect(() => {
    const part = location.hash.split("/")[1];
    if (part === "psd" || part === "mcp") {
      setLayer(part === "psd" ? 6 : 7);
      document.querySelector(".arch")?.scrollIntoView();
    }
  }, []);
  const c = localized[index],
    m = c.metrics[metric],
    gpu = c.id === "people-gpu",
    up = m && m.after > m.before;
  return (
    <section className="engineering">
      <small>ENGINEERING / CASE STUDIES</small>
      <h1>
        {t("每一次加速，", "Every speedup ")}
        <em>{t("都需要验证。", "needs evidence.")}</em>
      </h1>
      <p>
        {t(
          "切换案例，查看实验条件、技术决策与公开源码。",
          "Explore test conditions, engineering decisions, and the public implementation.",
        )}
      </p>
      <div className="caseTabs">
        {localized.map((item, i) => (
          <button
            key={item.id}
            aria-pressed={i === index}
            onClick={() => {
              choose(i);
              setMetric(0);
            }}
          >
            0{i + 1} {item.title}
          </button>
        ))}
      </div>
      <article className="study" key={index}>
        <section>
          <small>
            {c.status === "approved_public"
              ? gpu
                ? "Level A · Verified Benchmark"
                : "Level C · Engineering Case Study"
              : gpu
                ? t(
                    "公开报告已核 · 披露待审",
                    "Public report verified · Disclosure pending",
                  )
                : t(
                    "内部记录 · 原始证据与披露待审",
                    "Internal record · Evidence and disclosure pending",
                  )}
          </small>
          <h2>{c.title}</h2>
          <h3>{c.problem}</h3>
          <p>{c.decision}</p>
          {gpu ? (
            <>
              <a
                href={code + "docs/" + c.source}
                target="_blank"
                rel="noreferrer"
              >
                {t("公开实验报告", "Public benchmark report")} <ArrowUpRight />
              </a>{" "}
              <a
                href={code + "pvi_core/people/detection_device.py"}
                target="_blank"
                rel="noreferrer"
              >
                {t("设备选择源码", "Device selection source")} <ArrowUpRight />
              </a>
            </>
          ) : c.status === "approved_public" ? (
            <a href={code + c.source} target="_blank" rel="noreferrer">
              {t("公开实现", "Public implementation")} <ArrowUpRight />
            </a>
          ) : (
            <p className="tiny">
              {t("内部报告 · ", "Internal report · ")}
              {c.source}
            </p>
          )}
        </section>
        <section className="plot">
          {m ? (
            <>
              <div className="chips">
                {c.metrics.length > 1
                  ? c.metrics.map((mm, i) => (
                      <button
                        key={mm.label}
                        aria-pressed={metric === i}
                        onClick={() => setMetric(i)}
                      >
                        {mm.label}
                      </button>
                    ))
                  : m.label}
              </div>
              <div key={metric} aria-live="polite">
                <strong>
                  {up ? <ArrowUp /> : <ArrowDown />}
                  {up
                    ? t(
                        "提升至 " + (m.after / m.before).toFixed(2) + " 倍",
                        (m.after / m.before).toFixed(2) + "× throughput",
                      )
                    : t(
                        "缩短约 " +
                          Math.round((1 - m.after / m.before) * 100) +
                          "%",
                        "About " +
                          Math.round((1 - m.after / m.before) * 100) +
                          "% less time",
                      )}
                </strong>
                {[m.before, m.after].map((v, i) => (
                  <div key={i}>
                    <div className="row">
                      <span>
                        {gpu
                          ? ["CPU", "RTX 5080"][i]
                          : [t("基线", "Baseline"), t("候选", "Candidate")][i]}
                      </span>
                      <b>
                        {v} {m.unit}
                      </b>
                    </div>
                    <div className="track">
                      <i
                        style={{
                          width: (v / Math.max(m.before, m.after)) * 100 + "%",
                        }}
                      />
                    </div>
                  </div>
                ))}
                <p className="tiny">{m.note}</p>
              </div>
            </>
          ) : (
            <>
              <h3>{t("验证范围", "What was verified")}</h3>
              <p>{c.limits}</p>
              <a href={code + c.source} target="_blank" rel="noreferrer">
                {t("查看对应源码", "View source")} <ArrowUpRight />
              </a>
            </>
          )}
        </section>
      </article>
      <div className="notes">
        {[c.conditions, c.checks, c.limits].map((text, i) => (
          <section key={i}>
            <h3>
              {
                [
                  t("实验条件", "Test conditions"),
                  t("正确性验证", "Correctness checks"),
                  t("适用边界", "What the evidence covers"),
                ][i]
              }
            </h3>
            <p>{text}</p>
          </section>
        ))}
      </div>
      <section className="arch">
        <small>SYSTEM ARCHITECTURE</small>
        <h2>
          {t("从资产接入到人工判断", "From asset ingestion to human review")}
        </h2>
        <p>
          {t(
            "按职责阅读系统，选择一个模块查看公开实现。",
            "Choose a module to explore its responsibilities and public implementation.",
          )}
        </p>
        <div className="chips">
          {architecture.map(([title], i) => (
            <button
              key={i}
              onClick={() => setLayer(i)}
              aria-pressed={layer === i}
            >
              {title}
            </button>
          ))}
        </div>
        <div className="row">
          <h3>{architecture[layer][1]}</h3>
          <a
            href={code + architecture[layer][2]}
            target="_blank"
            rel="noreferrer"
          >
            {architecture[layer][2]} <ArrowUpRight />
          </a>
        </div>
      </section>
    </section>
  );
}
