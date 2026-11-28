import { useEffect, useRef, useState } from "react";
import { request } from "../../shared/api";

type Runtime = {
  data_dir: string;
  schema: string;
  worker_online: boolean;
  modules: { taxonomy: boolean; collections: boolean; vision_tagger: boolean };
  maintenance_mode: string;
};

export function RuntimeStatusPanel({
  onError,
  onJobs,
}: {
  onError: (e: unknown) => void;
  onJobs: () => void;
}) {
  const [value, setValue] = useState<Runtime | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const ticket = useRef(0);
  async function refresh() {
    const own = ++ticket.current;
    setBusy(true);
    setError("");
    try {
      const result = await request<Runtime>("/api/runtime/status");
      if (own === ticket.current) setValue(result);
    } catch (e) {
      if (own === ticket.current) {
        setValue(null);
        setError((e as Error).message);
        onError(e);
      }
    } finally {
      if (own === ticket.current) setBusy(false);
    }
  }
  useEffect(() => {
    void refresh();
    return () => {
      ticket.current++;
    };
  }, []);
  return (
    <div className="panel" aria-label="本机运行与维护">
      <h2>本机运行与维护</h2>
      <button disabled={busy} onClick={() => void refresh()}>
        刷新运行状态
      </button>
      {busy && <p role="status">正在核对当前服务…</p>}
      {error && (
        <p role="alert">
          运行状态读取失败：{error}。不代表后台已停止，请重新核对。
        </p>
      )}
      {value && (
        <>
          <p style={{ overflowWrap: "anywhere" }}>数据目录：{value.data_dir}</p>
          <p>
            API 已连接 · 后台工作进程{value.worker_online ? "在线" : "尚未在线"}{" "}
            · 数据库 {value.schema}
          </p>
          <p>
            标签管理{value.modules.taxonomy ? "启用" : "关闭"} · 相册
            {value.modules.collections ? "启用" : "关闭"} · 模型计算
            {value.modules.vision_tagger ? "启用" : "关闭"}
          </p>
        </>
      )}
      <p>
        双击项目目录中的 PVI.cmd 即可进入图库入口。需要维护时，在 PVI
        窗口选择“高级工具”。关闭浏览器不会停止后台，可在 PVI 窗口安全退出。
      </p>
      <p>
        路径诊断、根重定位、备份校验、恢复和缓存清理在停止 API
        与后台进程后执行。恢复只写新数据目录，不自动覆盖或切换当前库。
      </p>
      <p>
        恢复完成后，在默认入口选择“从其他位置打开已有图库”，选择恢复后的资料文件夹。缺少原模型设置时会明确提示，不会猜测执行。备份不包含原图或模型权重。
      </p>
      <button onClick={onJobs}>查看任务与失败恢复</button>
    </div>
  );
}
