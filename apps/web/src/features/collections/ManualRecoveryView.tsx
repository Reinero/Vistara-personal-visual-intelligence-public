import type { ManualWrites } from "./manualControllerTypes";
export function ManualRecoveryView({
  writes,
  supported,
  enabled,
  reentryName,
  editReentry,
}: {
  writes: ManualWrites;
  supported: boolean;
  enabled: boolean;
  reentryName: string;
  editReentry: (value: string) => void;
}) {
  return (
    <>
      {writes.pending && (
        <div className="notice">
          <h3>手动相册请求待确认</h3>
          <button disabled={writes.busy} onClick={() => void writes.resolve()}>
            查证手动相册操作
          </button>
          {writes.pending.needsName && (
            <label>
              重填精确原名称
              <input
                aria-label="重填精确原名称"
                value={reentryName}
                onChange={(e) => editReentry(e.target.value)}
                disabled={writes.busy}
              />
              <small>名称正文未存入浏览器；不要改变原空格或文字。</small>
            </label>
          )}
          {writes.pending.kind !== "LOOKUP" ? (
            <button
              disabled={
                writes.busy ||
                !supported ||
                (!enabled && !writes.pending.path.endsWith("/cancel"))
              }
              onClick={() => writes.retry(reentryName)}
            >
              重试原手动相册请求
            </button>
          ) : (
            <p>原恢复信息缺失或损坏，仅查证原 key，不重建新操作。</p>
          )}
        </div>
      )}
    </>
  );
}
