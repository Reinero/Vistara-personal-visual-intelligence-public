import type { ManualAlbumController } from "./useManualAlbumController";
import type { ManualRoute } from "./manualRoute";
import type { ManualWrites } from "./manualControllerTypes";
type Props = {
  controller: ManualAlbumController;
  route: ManualRoute;
  supported: boolean;
  enabled: boolean;
  writes: ManualWrites;
  go: (route: string) => void;
};
export function ManualAlbumDirectoryView({
  controller,
  route,
  supported,
  enabled,
  writes,
  go,
}: Props) {
  const { newName, validNewName, listState, targetId, create } = controller;
  const {
    items: albums,
    next: albumNext,
    busy: listBusy,
    error: historyError,
    loaded: listLoaded,
    load: list,
  } = controller.directory;
  const { albumId, assetId, sourceId } = route;
  const batchView = route.view === "batch" || route.view === "batch-history";
  return (
    <>
      {supported && !batchView && !albumId && !assetId && (
        <div className="panel">
          <h3>{sourceId ? "选择目标手动相册" : "创建与打开手动相册"}</h3>
          <label>
            新手动相册名称
            <input
              aria-label="新手动相册名称"
              value={newName}
              disabled={!enabled || writes.locked}
              onChange={(e) => {
                controller.editNewName(e.target.value);
              }}
            />
          </label>
          <button
            disabled={!enabled || writes.locked || !validNewName}
            onClick={() => void create()}
          >
            创建空手动相册
          </button>
          <p>
            名称去除首尾空白后1–100字符；允许重名，以ID区分。创建空相册不会消费选择快照。
          </p>
          {!sourceId && (
            <label>
              相册状态
              <select
                aria-label="手动相册状态"
                value={listState}
                onChange={(e) => controller.filterDirectory(e.target.value)}
              >
                <option value="ACTIVE">活动</option>
                <option value="ARCHIVED">已归档</option>
                <option value="ALL">全部</option>
              </select>
            </label>
          )}
          <button disabled={listBusy} onClick={() => void list()}>
            刷新手动相册列表
          </button>
          {historyError && <p role="alert">列表读取失败：{historyError}</p>}
          {listLoaded && !listBusy && !historyError && !albums.length && (
            <p>当前范围没有手动相册；不会自动创建或扩大范围。</p>
          )}
          {sourceId ? (
            <label>
              目标手动相册
              <select
                aria-label="目标手动相册"
                value={targetId}
                disabled={writes.locked}
                onChange={(e) => {
                  controller.chooseTarget(e.target.value);
                }}
              >
                <option value="">请选择</option>
                {albums.map((a) => (
                  <option key={a.album_id} value={a.album_id}>
                    {a.name} · {a.album_id.slice(0, 8)}
                  </option>
                ))}
              </select>
            </label>
          ) : (
            <ul>
              {albums.map((a) => (
                <li key={a.album_id}>
                  <button
                    disabled={writes.locked}
                    onClick={() => go(`manual-albums/${a.album_id}`)}
                  >
                    {a.name} · 手动固定 · {a.member_count} 项 ·{" "}
                    {a.album_id.slice(0, 8)} ·{" "}
                    {a.state === "ARCHIVED" ? "已归档" : "活动"}
                  </button>
                </li>
              ))}
            </ul>
          )}
          {albumNext && (
            <button disabled={listBusy} onClick={() => void list(albumNext)}>
              更多手动相册
            </button>
          )}
        </div>
      )}
    </>
  );
}

export function ManualAlbumMetadataView({
  controller,
  route,
  writes,
  go,
}: Omit<Props, "supported" | "enabled">) {
  const {
    album,
    name,
    nameDirty,
    archiveConfirmed,
    validName,
    readable,
    reading,
    refresh: loadAlbum,
    change: changeAlbum,
  } = controller;
  const { albumId } = route;
  return (
    <>
      {album && (
        <div className="panel">
          <h3>{album.name} · 手动固定成员</h3>
          <p>
            相册ID {album.album_id} · 版本 {album.revision} ·{" "}
            {album.state === "ARCHIVED" ? "已归档" : "活动"}
          </p>
          <p>
            成员总量 {album.member_count}；
            {album.counts_status === "READY"
              ? `可预览 ${album.visible_count}，不可预览 ${album.unavailable_count}`
              : "资格计数未启用，成员身份仍保留"}
          </p>
          <button
            disabled={writes.busy || reading}
            onClick={() => void loadAlbum()}
          >
            刷新手动相册版本
          </button>
          {album.active_batch_id && (
            <p role="status">
              相册正在处理成员批次，名称、顺序和其他成员修改暂时锁定。
              <button
                disabled={writes.locked}
                onClick={() =>
                  go(`manual-member-batches/${album.active_batch_id}`)
                }
              >
                打开活动成员批次
              </button>
            </p>
          )}
          {albumId && (
            <>
              <label>
                手动相册名称
                <input
                  aria-label="手动相册名称"
                  value={name}
                  disabled={
                    writes.locked ||
                    !readable ||
                    !album.available_actions.rename.allowed
                  }
                  onChange={(e) => {
                    controller.editName(e.target.value);
                  }}
                />
              </label>
              <button
                disabled={
                  writes.locked ||
                  !readable ||
                  !validName ||
                  !album.available_actions.rename.allowed
                }
                onClick={() => void changeAlbum("rename")}
              >
                保存相册名称
              </button>
              {album.state === "ACTIVE" ? (
                <div className="notice">
                  <label>
                    <input
                      type="checkbox"
                      checked={archiveConfirmed}
                      disabled={
                        writes.locked ||
                        !album.available_actions.archive.allowed
                      }
                      onChange={(e) =>
                        controller.confirmArchive(e.target.checked)
                      }
                    />
                    确认归档相册，仅隐藏入口，不删除成员或原图
                  </label>
                  <button
                    disabled={
                      writes.locked ||
                      !readable ||
                      !archiveConfirmed ||
                      !album.available_actions.archive.allowed
                    }
                    onClick={() => void changeAlbum("archive")}
                  >
                    归档手动相册
                  </button>
                </div>
              ) : (
                <button
                  disabled={
                    writes.locked ||
                    !readable ||
                    !album.available_actions.restore.allowed
                  }
                  onClick={() => void changeAlbum("restore")}
                >
                  恢复手动相册
                </button>
              )}
            </>
          )}
        </div>
      )}
    </>
  );
}
