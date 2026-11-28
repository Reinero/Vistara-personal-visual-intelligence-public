import { useEffect, useRef, useState } from "react";
import { APIError, request } from "../../shared/api";
import type { ManualControllerContext } from "./manualControllerTypes";
import type { ManualAlbumController } from "./useManualAlbumController";
import type { Recovery, Result } from "./manualRecovery";
import { MANUAL_ALBUMS as ALBUMS } from "./manualRoute";
import type { Member, MemberPage } from "./manualTypes";
import { useManualPagedRead } from "./useManualPagedRead";

export type MemberSelectionScope =
  "EXPLICIT_IDS" | "CURRENT_PAGE" | "ALL_MEMBERS";
type CheckedOrigin = {
  album: string;
  revision: number;
  catalog: number;
  visibility: string;
};

/** Owns membership read context and drafts; selection publication is delegated. */
export function useManualMembersController({
  route,
  supported,
  enabled,
  dataKey,
  writes,
  albumController,
}: ManualControllerContext & {
  albumController: ManualAlbumController;
}) {
  const { album, readable } = albumController;
  const [visibility, setVisibility] = useState<"VISIBLE" | "ALL_IDENTITIES">(
    "VISIBLE",
  );
  const [checked, setChecked] = useState<string[]>([]),
    [origin, setOrigin] = useState<CheckedOrigin | null>(null);
  const [moveAsset, setMoveAsset] = useState(""),
    [moveBefore, setMoveBefore] = useState(""),
    [moveDirty, setMoveDirty] = useState(false);
  const owner = useRef<string | null>(route.albumId),
    previousRaw = useRef<string | null>(null),
    previousData = useRef(dataKey);
  const page = useManualPagedRead<Member, MemberPage>({
    ownerKey: route.albumId ? `members:${route.albumId}:${visibility}` : null,
    readPage: (cursor, signal) =>
      request(
        `${ALBUMS}/${route.albumId}/members?visibility=${visibility}&limit=50${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
        { signal },
      ),
    validatePage: (value, first) => {
      if (
        !album ||
        value.album_id !== route.albumId ||
        value.album_revision !== album.revision ||
        value.visibility !== visibility ||
        value.store_id !== album.store_id
      )
        throw new APIError(
          "MANUAL_CONTEXT_MISMATCH",
          "成员版本或相册已变化，请刷新原相册",
          409,
        );
      if (value.catalog_revision !== first.catalog_revision)
        throw new APIError("CURSOR_STALE", "成员资格水位已变化，请刷新", 409);
    },
  });
  const lastPage = page.lastPage
    ? {
        ids: page.lastPage.items.map((value) => value.asset_id),
        cursor: page.lastCursor,
        data: page.lastPage,
      }
    : null;
  const checkedStale = Boolean(
    checked.length &&
    (!origin ||
      !lastPage ||
      origin.album !== route.albumId ||
      origin.revision !== album?.revision ||
      origin.revision !== lastPage.data.album_revision ||
      origin.catalog !== lastPage.data.catalog_revision ||
      origin.visibility !== visibility),
  );
  useEffect(() => {
    if (previousRaw.current === route.raw) return;
    const sameAlbum = Boolean(route.albumId && owner.current === route.albumId);
    previousRaw.current = route.raw;
    owner.current = route.albumId;
    if (!sameAlbum) {
      setMoveAsset("");
      setMoveBefore("");
      setMoveDirty(false);
      setChecked([]);
      setOrigin(null);
    }
    if (route.memberSelectionId) setVisibility("ALL_IDENTITIES");
    else if (!sameAlbum) setVisibility("VISIBLE");
  }, [route.raw]);
  useEffect(() => {
    if (
      !route.albumId ||
      !album ||
      album.album_id !== route.albumId ||
      !supported
    )
      return;
    const clear =
      previousData.current !== dataKey || !enabled || album.state !== "ACTIVE";
    page.invalidate(clear);
    previousData.current = dataKey;
    if (
      (!enabled || album.state !== "ACTIVE") &&
      visibility !== "ALL_IDENTITIES"
    ) {
      setVisibility("ALL_IDENTITIES");
      return;
    }
    void page.load();
  }, [
    route.albumId,
    album?.revision,
    album?.state,
    visibility,
    enabled,
    dataKey,
  ]);
  function changeVisibility(value: "VISIBLE" | "ALL_IDENTITIES") {
    if (value === visibility) return;
    if (
      checked.length &&
      !window.confirm("切换成员显示范围会清空当前勾选，是否继续？")
    )
      return;
    page.invalidate(true);
    setChecked([]);
    setOrigin(null);
    setVisibility(value);
  }
  function toggle(id: string, value: boolean) {
    const next = value
      ? [...checked, id]
      : checked.filter((item) => item !== id);
    if (!next.length) setOrigin(null);
    else if (!checked.length && lastPage && album)
      setOrigin({
        album: album.album_id,
        revision: lastPage.data.album_revision,
        catalog: lastPage.data.catalog_revision,
        visibility,
      });
    setChecked(next);
  }
  function selectionInput(scope: MemberSelectionScope, ids?: string[]) {
    if (
      !album ||
      !lastPage ||
      !readable ||
      writes.locked ||
      !enabled ||
      !album.available_actions.member_selection.allowed
    )
      return null;
    if (lastPage.data.album_revision !== album.revision) {
      page.reject("相册版本已变化，请刷新成员后再选择。");
      return null;
    }
    if (scope === "EXPLICIT_IDS" && ids === undefined && checkedStale) {
      page.reject("旧勾选上下文已变化，请显式清空后重新核对成员。");
      return null;
    }
    const assetIds =
      scope === "ALL_MEMBERS"
        ? []
        : scope === "CURRENT_PAGE"
          ? lastPage.ids
          : (ids ?? checked);
    if (scope !== "ALL_MEMBERS" && !assetIds.length) return null;
    if (
      checked.length &&
      (checkedStale ||
        assetIds.length !== checked.length ||
        assetIds.some((id, index) => id !== checked[index])) &&
      !window.confirm("本次准备的明确范围将替换当前尚未冻结的勾选，是否继续？")
    )
      return null;
    return {
      selection_schema_version: 2,
      expected_revision: album.revision,
      scope,
      asset_ids: assetIds,
      visibility: scope === "ALL_MEMBERS" ? "ALL_IDENTITIES" : visibility,
      page_cursor: scope === "CURRENT_PAGE" ? lastPage.cursor : null,
      page_limit: 50,
      expected_store_id: album.store_id,
      expected_catalog_revision: lastPage.data.catalog_revision,
    };
  }
  async function saveMove() {
    if (
      !album ||
      !readable ||
      writes.locked ||
      !enabled ||
      !album.available_actions.move.allowed ||
      !moveAsset
    )
      return;
    const path = `${ALBUMS}/${album.album_id}/move-member`,
      body = {
        expected_revision: album.revision,
        asset_id: moveAsset,
        before_asset_id: moveBefore || null,
      };
    await writes.write(path, body, {
      path,
      kind: "ALBUM",
      albumId: album.album_id,
      storeId: album.store_id,
      body,
    });
  }
  function acknowledge(value: Result, recovery: Recovery) {
    if (recovery.path.endsWith("/move-member") || "batch_id" in value)
      setMoveDirty(false);
    if (!["SELECTION_CANCEL", "ALBUM"].includes(recovery.kind)) {
      setChecked([]);
      setOrigin(null);
    }
  }
  const showImages =
    supported &&
    readable &&
    !writes.locked &&
    !page.busy &&
    enabled &&
    album?.state === "ACTIVE" &&
    visibility === "VISIBLE" &&
    !page.error;
  return {
    members: page.items,
    memberNext: page.next,
    memberBusy: page.busy,
    memberError: page.error,
    lastPage,
    visibility,
    checked,
    checkedStale,
    moveAsset,
    moveBefore,
    moveDirty,
    showImages,
    dirty: moveDirty || checked.length > 0,
    refresh: page.load,
    invalidate: page.cancel,
    reject: page.reject,
    acknowledge,
    selectionInput,
    changeVisibility,
    toggle,
    saveMove,
    clearChecked: () => {
      setChecked([]);
      setOrigin(null);
    },
    chooseMove: (id: string) => {
      setMoveAsset(id);
      setMoveBefore("");
      setMoveDirty(true);
    },
    editMoveBefore: (id: string) => {
      setMoveBefore(id);
      setMoveDirty(true);
    },
  };
}
export type ManualMembersController = ReturnType<
  typeof useManualMembersController
>;
