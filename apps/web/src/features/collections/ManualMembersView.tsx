import { RenditionImage } from "../library/RenditionImage";
import {
  ThumbnailSizeControl,
  useThumbnailSize,
} from "../library/ThumbnailSizeControl";
import { PrivateImage } from "../../shared/PrivateImage";
import type { ManualMembersController } from "./useManualMembersController";
import type { ManualSelectionController } from "./useManualSelectionController";
import type { ManualAlbumController } from "./useManualAlbumController";
import type { ManualWrites } from "./manualControllerTypes";
import type { useManualPreview } from "./useManualPreview";
import { eligibility } from "./manualViewLabels";
export function ManualMembersView({
  controller,
  layered = false,
  dataKey = "",
  albumController,
  selectionController,
  albumId,
  enabled,
  selectorV2,
  writes,
  preview,
}: {
  controller: ManualMembersController;
  layered?: boolean;
  dataKey?: string;
  albumController: ManualAlbumController;
  selectionController: ManualSelectionController;
  albumId: string | null;
  enabled: boolean;
  selectorV2: boolean;
  writes: ManualWrites;
  preview: ReturnType<typeof useManualPreview>;
}) {
  const [thumbnailSize, setThumbnailSize] = useThumbnailSize();
  const { album, readable } = albumController;
  const {
    members,
    memberNext,
    memberBusy,
    memberError,
    lastPage,
    checked,
    checkedStale,
    visibility,
    moveAsset,
    moveBefore,
    moveDirty,
    showImages,
    refresh: loadMembers,
  } = controller;
  const prepareRemove = selectionController.prepareRemove;
  const changeAlbum = (_action: "move") => controller.saveMove();
  return (
    <>
      {albumId && album && (
        <div className="panel">
          <h3>固定成员与顺序</h3>
          {layered && (
            <ThumbnailSizeControl
              value={thumbnailSize}
              onChange={setThumbnailSize}
            />
          )}
          <label>
            成员显示范围
            <select
              aria-label="成员显示范围"
              value={visibility}
              disabled={memberBusy || !enabled || album.state === "ARCHIVED"}
              onChange={(e) =>
                controller.changeVisibility(
                  e.target.value as "VISIBLE" | "ALL_IDENTITIES",
                )
              }
            >
              <option value="VISIBLE">仅可预览成员</option>
              <option value="ALL_IDENTITIES">
                全部身份（含隐藏/失联，不加载图片）
              </option>
            </select>
          </label>
          <button disabled={memberBusy} onClick={() => void loadMembers()}>
            刷新手动相册成员
          </button>
          {memberBusy && <p>正在读取成员，旧列表等待核验…</p>}
          {memberError && (
            <p role="alert">
              成员读取失败：{memberError}
              。旧成员不代表最新资格，请刷新相册版本和成员。
            </p>
          )}
          <p>
            按完整成员顺序排列；可预览过滤不会改变隐藏成员的位置。已勾选{" "}
            {checked.length} 项。
          </p>
          {checkedStale && (
            <p role="status">
              原勾选已因版本或资格变化过期，身份仍保留但不可直接提交；请清空后按当前成员重新选择。
            </p>
          )}
          <button
            disabled={writes.locked || !checked.length}
            onClick={() => {
              controller.clearChecked();
            }}
          >
            清空成员勾选
          </button>
          <div className="toolbar">
            <button
              disabled={
                writes.locked ||
                checkedStale ||
                !enabled ||
                !selectorV2 ||
                !lastPage ||
                !checked.length ||
                !album.available_actions.member_selection.allowed
              }
              onClick={() => void prepareRemove("EXPLICIT_IDS")}
            >
              准备移除勾选成员
            </button>
            <button
              disabled={
                writes.locked ||
                !enabled ||
                !selectorV2 ||
                !lastPage?.ids.length ||
                !album.available_actions.member_selection.allowed
              }
              onClick={() => void prepareRemove("CURRENT_PAGE")}
            >
              准备移除最近一页成员
            </button>
            <button
              disabled={
                writes.locked ||
                !enabled ||
                !selectorV2 ||
                !lastPage ||
                !album.member_count ||
                !album.available_actions.member_selection.allowed
              }
              onClick={() => void prepareRemove("ALL_MEMBERS")}
            >
              准备移除全部固定成员
            </button>
          </div>
          <ul className="manual-member-list">
            {members.map((m) => (
              <li key={m.asset_id}>
                <label>
                  <input
                    type="checkbox"
                    aria-label={`选择成员 ${m.asset_id}`}
                    checked={checked.includes(m.asset_id)}
                    disabled={
                      writes.locked ||
                      checkedStale ||
                      !enabled ||
                      !selectorV2 ||
                      !lastPage ||
                      !album.available_actions.member_selection.allowed
                    }
                    onChange={(e) =>
                      controller.toggle(m.asset_id, e.target.checked)
                    }
                  />
                  第 {m.position} 位 · {m.display_name || m.asset_id}
                </label>
                <small>{eligibility[m.eligibility] || m.eligibility}</small>
                {showImages && m.eligibility === "AVAILABLE" && (
                  <button
                    type="button"
                    className="manual-preview-button"
                    style={
                      layered
                        ? { width: thumbnailSize, maxWidth: "100%" }
                        : undefined
                    }
                    aria-label={`查看成员图片 ${m.position}`}
                    ref={(node) => preview.buttonRef(m.asset_id, node)}
                    disabled={preview.opening}
                    onClick={() => void preview.open(m.asset_id)}
                  >
                    {layered ? (
                      <RenditionImage
                        assetId={m.asset_id}
                        alt={m.display_name || "相册成员"}
                        size={thumbnailSize}
                        origin={{
                          kind: "MANUAL_ALBUM",
                          album_id: album.album_id,
                          expected_album_revision: album.revision,
                          visibility: "VISIBLE",
                        }}
                        dataKey={dataKey}
                      />
                    ) : (
                      <PrivateImage
                        assetId={m.asset_id}
                        alt={m.display_name || "相册成员"}
                      />
                    )}
                  </button>
                )}
                <button
                  disabled={
                    writes.locked ||
                    !enabled ||
                    !selectorV2 ||
                    !lastPage ||
                    !album.available_actions.member_selection.allowed
                  }
                  onClick={() =>
                    void prepareRemove("EXPLICIT_IDS", [m.asset_id])
                  }
                >
                  移除此成员 {m.position}
                </button>
                <button
                  disabled={
                    writes.locked ||
                    !enabled ||
                    !album.available_actions.move.allowed
                  }
                  onClick={() => {
                    controller.chooseMove(m.asset_id);
                  }}
                >
                  调整此成员顺序 {m.position}
                </button>
              </li>
            ))}
          </ul>
          {memberNext && (
            <button
              disabled={memberBusy}
              onClick={() => void loadMembers(memberNext)}
            >
              更多手动相册成员
            </button>
          )}
          {!memberBusy && !memberError && !members.length && (
            <p>当前显示范围没有成员；不会因此删除相册中的其他身份。</p>
          )}
          {moveAsset && (
            <div className="notice">
              {moveDirty && (
                <p role="status">
                  成员顺序草稿尚未提交，其他操作不会保存该顺序。
                </p>
              )}
              <p>
                移动成员 {moveAsset}
                ；目标来自已加载成员，可先加载更多或切换全部身份。
              </p>
              <label>
                放到哪个成员之前
                <select
                  aria-label="放到哪个成员之前"
                  value={moveBefore}
                  disabled={writes.locked}
                  onChange={(e) => {
                    controller.editMoveBefore(e.target.value);
                  }}
                >
                  <option value="">移到完整相册末尾</option>
                  {members.map((m) => (
                    <option key={m.asset_id} value={m.asset_id}>
                      第{m.position}位 · {m.display_name || m.asset_id}
                    </option>
                  ))}
                </select>
              </label>
              <button
                disabled={
                  writes.locked ||
                  !readable ||
                  !album.available_actions.move.allowed
                }
                onClick={() => void changeAlbum("move")}
              >
                保存成员顺序
              </button>
            </div>
          )}
        </div>
      )}
    </>
  );
}
