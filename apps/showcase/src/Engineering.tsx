import { useState, useEffect } from "react";
import { ArrowUpRight, ArrowDown, ArrowUp } from "lucide-react";
import { cases, code } from "./data";
const layers = [
  [
    "资产接入",
    "接收入库作业，跟踪图片进入图库的过程。",
    "pvi_core/workflows/ingest.py",
  ],
  [
    "视觉认知",
    "检测人脸并提取 CCIP 特征，供后续聚类使用。",
    "pvi_core/people/infer.py",
  ],
  [
    "任务编排",
    "按冻结配方调度打标，在检查点记录可恢复的进度。",
    "pvi_core/workflows/tagging.py",
  ],
  [
    "数据与索引",
    "保存和复用人物检测回执，减少重复处理。",
    "pvi_core/people/receipts.py",
  ],
  [
    "服务接口",
    "接收参考人脸、检索扩充候选，确认时校验目标。",
    "services/api/people_expansion.py",
  ],
  [
    "应用交互",
    "呈现扩充候选，允许用户比较人脸并决定归属。",
    "apps/client/js/pvi_people_expansion.js",
  ],
  [
    "PSD 预览",
    "将图层显隐、独显、不透明度与视口交给预览渲染器。",
    "services/api/psd_preview.py",
  ],
  [
    "外部 MCP",
    "授权的外部服务以只读模式创建，不开放内部写操作。",
    "services/agent/external_mcp.py",
  ],
];
export function Engineering() {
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
  const c = cases[index],
    m = c.metrics[metric],
    gpu = c.id === "people-gpu",
    up = m && m.after > m.before;
  return (
    <section className="engineering">
      <small>ENGINEERING / CASE STUDIES</small>
      <h1>
        每一次加速，<em>都需要验证。</em>
      </h1>
      <p>切换案例，查看实验条件、技术决策与公开源码。</p>
      <div className="caseTabs">
        {cases.map((item, i) => (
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
                ? "公开报告已核 · 披露待审"
                : "内部记录 · 原始证据与披露待审"}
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
                公开实验报告 <ArrowUpRight />
              </a>{" "}
              <a
                href={code + "pvi_core/people/detection_device.py"}
                target="_blank"
                rel="noreferrer"
              >
                设备选择源码 <ArrowUpRight />
              </a>
            </>
          ) : c.status === "approved_public" ? (
            <a href={code + c.source} target="_blank" rel="noreferrer">
              公开实现 <ArrowUpRight />
            </a>
          ) : (
            <p className="tiny">内部报告 · {c.source}</p>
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
                    ? "提升至 " + (m.after / m.before).toFixed(2) + " 倍"
                    : "缩短约 " +
                      Math.round((1 - m.after / m.before) * 100) +
                      "%"}
                </strong>
                {[m.before, m.after].map((v, i) => (
                  <div key={i}>
                    <div className="row">
                      <span>
                        {gpu ? ["CPU", "RTX 5080"][i] : ["基线", "候选"][i]}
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
              <h3>验证范围</h3>
              <p>{c.limits}</p>
              <a href={code + c.source} target="_blank" rel="noreferrer">
                查看对应源码 <ArrowUpRight />
              </a>
            </>
          )}
        </section>
      </article>
      <div className="notes">
        {[c.conditions, c.checks, c.limits].map((text, i) => (
          <section key={i}>
            <h3>{["实验条件", "正确性验证", "适用边界"][i]}</h3>
            <p>{text}</p>
          </section>
        ))}
      </div>
      <section className="arch">
        <small>SYSTEM ARCHITECTURE</small>
        <h2>从资产接入到人工判断</h2>
        <p>按职责阅读系统，选择一个模块查看公开实现。</p>
        <div className="chips">
          {layers.map(([title], i) => (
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
          <h3>{layers[layer][1]}</h3>
          <a href={code + layers[layer][2]} target="_blank" rel="noreferrer">
            {layers[layer][2]} <ArrowUpRight />
          </a>
        </div>
      </section>
    </section>
  );
}
