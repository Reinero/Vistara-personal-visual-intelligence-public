import type { ManualSelectionController } from "./useManualSelectionController";
import type { ManualAlbumController } from "./useManualAlbumController";
import type { ManualWrites } from "./manualControllerTypes";
import { selectionText } from "./manualViewLabels";
export function ManualSelectionView({
  controller,
  albumController,
  enabled,
  writes,
  go,
}: {
  controller: ManualSelectionController;
  albumController: ManualAlbumController;
  enabled: boolean;
  writes: ManualWrites;
  go: (route: string) => void;
}) {
  const {
    selection,
    operation,
    acceptConfirmed,
    refresh: loadSelection,
    cancel: cancelSelection,
    accept: acceptMembers,
  } = controller;
  const { album, readable } = albumController;
  return (
    <>
      {selection && (
        <div className="panel">
          <h3>
            {selection.selection_schema_version === 2
              ? "本相册移除专用快照"
              : "图库固定选择"}
          </h3>
          <p>
            选择 {selection.selection_id} ·{" "}
            {selectionText[selection.state] || selection.state} · 固定{" "}
            {selection.item_count ?? "待准备"} 张
          </p>
          {selection.error && (
            <p role="alert">
              {selection.error.code} · {selection.error.message}
            </p>
          )}
          <button disabled={writes.busy} onClick={() => void loadSelection()}>
            刷新成员选择状态
          </button>
          {selection.available_actions.cancel.allowed && (
            <button
              disabled={writes.locked}
              onClick={() => void cancelSelection()}
            >
              取消成员选择准备
            </button>
          )}
          {selection.usage ? (
            <p>
              此快照已被使用。
              <button
                disabled={writes.locked}
                onClick={() =>
                  go(
                    selection.usage!.owner === "collections.manual_members"
                      ? `manual-member-batches/${selection.usage!.batch_id}`
                      : `organization-batches/${selection.usage!.batch_id}`,
                  )
                }
              >
                打开已接受批次
              </button>
            </p>
          ) : (
            <>
              <label>
                成员动作
                <select
                  aria-label="成员动作"
                  value={operation}
                  disabled={
                    selection.selection_schema_version === 2 || writes.locked
                  }
                  onChange={(e) => {
                    controller.editOperation(
                      e.target.value as "ADD" | "REMOVE",
                    );
                  }}
                >
                  <option value="ADD">添加到相册</option>
                  <option value="REMOVE">从相册移除</option>
                </select>
              </label>
              <p>
                只改变相册关系，既有成员不重复添加；移除没有批次撤销，误移除后需重新冻结并添加。隐藏/失联项移除不要求文件可读。
              </p>
              <label>
                <input
                  type="checkbox"
                  checked={acceptConfirmed}
                  disabled={
                    writes.locked ||
                    !enabled ||
                    !album ||
                    !readable ||
                    selection.state !== "READY"
                  }
                  onChange={(e) => {
                    controller.confirmAccept(e.target.checked);
                  }}
                />
                确认将固定 {selection.item_count ?? 0} 张图片
                {operation === "ADD" ? "添加到" : "移出"}目标相册{" "}
                {album?.name || "（待选择）"}
              </label>
              <button
                disabled={
                  writes.locked ||
                  !enabled ||
                  !readable ||
                  !acceptConfirmed ||
                  !album?.available_actions.accept.allowed ||
                  selection.state !== "READY"
                }
                onClick={() => void acceptMembers()}
              >
                接受成员批次
              </button>
            </>
          )}
        </div>
      )}
    </>
  );
}
