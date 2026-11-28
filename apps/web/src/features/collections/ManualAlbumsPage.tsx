import { AssetDetail } from "../library/AssetDetail";
import type { ManualAlbumsPageProps } from "./manualRoute";
import { useManualWorkspace } from "./useManualWorkspace";
import {
  ManualAlbumDirectoryView,
  ManualAlbumMetadataView,
} from "./ManualAlbumViews";
import { ManualMembersView } from "./ManualMembersView";
import { ManualSelectionView } from "./ManualSelectionView";
import { ManualBatchView, ManualBatchHistoryView } from "./ManualBatchViews";
import { ManualRecoveryView } from "./ManualRecoveryView";

/** Route shell: public props and route behavior remain the App contract. */
export function ManualAlbumsPage(props: ManualAlbumsPageProps) {
  const { supported, enabled, selectorV2 } = props;
  const workspace = useManualWorkspace(props);
  const { route, writes, preview, go, fail, error, afterFocus } = workspace;
  return (
    <section aria-label="手动相册" className="panel manual-albums">
      <h2>手动相册 · 固定成员</h2>
      <p>
        成员由你明确添加或移除；与智能相册的动态规则独立。不移动、不删除、不回写原图。
      </p>
      <p ref={afterFocus} role="status" tabIndex={-1}>
        {writes.message}
      </p>
      {writes.error && <p role="alert">{writes.error}</p>}
      {error && <p role="alert">{error}</p>}
      {preview.notice && <p role="status">{preview.notice}</p>}
      {preview.opening && <p role="status">正在核验相册与图片预览资格…</p>}
      {preview.detail && (
        <AssetDetail
          detail={preview.detail}
          continuous={props.continuous && enabled}
          layered={props.layered && enabled}
          navigationOrigin={
            workspace.album.album
              ? {
                  kind: "MANUAL_ALBUM",
                  album_id: workspace.album.album.album_id,
                  expected_album_revision: workspace.album.album.revision,
                  visibility: "VISIBLE",
                }
              : undefined
          }
          onClose={preview.close}
          onNotice={preview.setNotice}
          onError={fail}
          backLabel="返回手动相册"
        />
      )}
      <div hidden={Boolean(preview.detail)}>
        {!supported ? (
          <p>当前服务尚未实现手动相册，请使用匹配的数据和服务版本。</p>
        ) : (
          !enabled && (
            <p role="alert">
              手动相册模块已停用：保留元数据、历史、回执与取消入口；不展示图片或接受新修改。
            </p>
          )
        )}
        {writes.foreign && <p role="alert">其他页面有待确认请求，请先恢复。</p>}
        <div className="toolbar">
          <button disabled={writes.busy} onClick={() => go("manual-albums")}>
            手动相册列表
          </button>
          <button
            disabled={writes.busy}
            onClick={() => go("manual-member-batches")}
          >
            成员批次历史
          </button>
          <button disabled={writes.busy} onClick={() => go("browse")}>
            返回浏览与整理
          </button>
        </div>
        <ManualRecoveryView
          writes={writes}
          supported={supported}
          enabled={enabled}
          reentryName={workspace.reentryName}
          editReentry={workspace.editReentry}
        />
        {route.assetId && (
          <div className="panel">
            <h3>加入手动相册前固定此图片</h3>
            <p>
              图片身份 {route.assetId}
              。仅可添加当前可用、未隐藏图片；准备不会直接改变成员。
            </p>
            <button
              disabled={!enabled || writes.locked}
              onClick={() => void workspace.selection.prepareAsset()}
            >
              准备这张图片的固定快照
            </button>
          </div>
        )}
        <ManualAlbumDirectoryView
          controller={workspace.album}
          route={route}
          supported={supported}
          enabled={enabled}
          writes={writes}
          go={go}
        />
        <ManualAlbumMetadataView
          controller={workspace.album}
          route={route}
          writes={writes}
          go={go}
        />
        <ManualSelectionView
          controller={workspace.selection}
          albumController={workspace.album}
          enabled={enabled}
          writes={writes}
          go={go}
        />
        <ManualMembersView
          layered={props.layered}
          dataKey={props.dataKey}
          controller={workspace.members}
          albumController={workspace.album}
          selectionController={workspace.selection}
          albumId={route.albumId}
          enabled={enabled}
          selectorV2={selectorV2}
          writes={writes}
          preview={preview}
        />
        {route.view === "batch-history" && (
          <ManualBatchHistoryView
            controller={workspace.batch}
            supported={supported}
            writes={writes}
            go={go}
          />
        )}
        <ManualBatchView
          controller={workspace.batch}
          enabled={enabled}
          writes={writes}
          go={go}
        />
      </div>
    </section>
  );
}
