import { useEffect, useRef, useState } from "react";
import { APIError, request } from "../../shared/api";
import { hash, type Recovery, type Result } from "./manualRecovery";
import {
  MANUAL_ALBUMS as ALBUMS,
  MANUAL_BATCHES as BATCHES,
} from "./manualRoute";
import type { ManualControllerContext } from "./manualControllerTypes";
import type { ManualAlbumController } from "./useManualAlbumController";
import type {
  ManualMembersController,
  MemberSelectionScope,
} from "./useManualMembersController";
import type { Selection } from "./manualTypes";

/** Owns prepared selection identity, its polling, and accept/prepare intent. */
export function useManualSelectionController({
  route,
  supported,
  enabled,
  writes,
  fail,
  selectorV2,
  albumController,
  members,
}: ManualControllerContext & {
  selectorV2: boolean;
  albumController: ManualAlbumController;
  members: ManualMembersController;
}) {
  const { album, readable } = albumController;
  const [selection, setSelection] = useState<Selection | null>(null),
    [selectionId, setSelectionId] = useState(route.selectionId);
  const [operation, setOperation] = useState<"ADD" | "REMOVE">("ADD"),
    [acceptConfirmed, setAcceptConfirmed] = useState(false),
    [dirty, setDirty] = useState(false);
  const sequence = useRef(0),
    alive = useRef(true),
    latest = useRef({
      id: selectionId,
      albumId: route.albumId,
      route: route.raw,
    });
  latest.current = {
    id: selectionId,
    albumId: route.albumId,
    route: route.raw,
  };
  const flight = useRef<{ id: string; ticket: number } | null>(null);
  function invalidate() {
    sequence.current++;
    flight.current = null;
  }
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      invalidate();
    };
  }, []);
  async function refresh(id = selectionId) {
    if (!id || !supported || flight.current?.id === id) return;
    const ticket = ++sequence.current;
    flight.current = { id, ticket };
    try {
      const value = await request<Selection>(`/api/asset-selections/${id}`);
      if (
        !alive.current ||
        ticket !== sequence.current ||
        latest.current.id !== id
      )
        return;
      if (
        ![1, 2].includes(value.selection_schema_version || 1) ||
        value.selection_id !== id ||
        (value.selection_schema_version === 2 &&
          value.album_id !== latest.current.albumId)
      )
        throw new APIError(
          "SELECTION_CONTEXT_MISMATCH",
          "快照与当前相册不一致",
          409,
        );
      setSelection(value);
      if (value.selection_schema_version === 2) setOperation("REMOVE");
      return true;
    } catch (e) {
      if (alive.current && ticket === sequence.current) {
        setSelection(null);
        fail(e);
      }
      return false;
    } finally {
      if (flight.current?.ticket === ticket) flight.current = null;
    }
  }
  useEffect(() => {
    invalidate();
    setSelection(null);
    setSelectionId(route.selectionId);
    latest.current.id = route.selectionId;
    setAcceptConfirmed(false);
    setDirty(false);
    if (supported && route.selectionId) void refresh(route.selectionId);
  }, [route.raw, supported]);
  useEffect(() => {
    setAcceptConfirmed(false);
  }, [
    operation,
    albumController.targetId,
    selection?.revision,
    album?.revision,
  ]);
  useEffect(() => {
    if (selection?.state !== "PREPARING" || writes.locked) return;
    const timer = setInterval(() => void refresh(), 1200);
    return () => clearInterval(timer);
  }, [selection?.state, selectionId, writes.locked]);
  function acknowledge(value: Result, _recovery: Recovery) {
    setDirty(false);
    setAcceptConfirmed(false);
    if ("selection_id" in value && !("batch_id" in value)) {
      setSelection(value);
      setSelectionId(value.selection_id);
      latest.current.id = value.selection_id;
      if (value.selection_schema_version === 2) {
        setOperation("REMOVE");
        latest.current.albumId = value.album_id || null;
      }
    }
  }
  async function prepareRemove(scope: MemberSelectionScope, ids?: string[]) {
    if (!selectorV2) return;
    const body = members.selectionInput(scope, ids);
    if (!body || !album) return;
    const path = `${ALBUMS}/${album.album_id}/member-selection`;
    await writes.write(path, body, {
      path,
      kind: "SELECTION",
      albumId: album.album_id,
      storeId: album.store_id,
      body,
      inputIdentityHash: await hash({
        scope,
        asset_ids: body.asset_ids,
        page_cursor: body.page_cursor,
        page_limit: 50,
      }),
    });
  }
  async function prepareAsset() {
    if (!route.assetId || !enabled || writes.locked) return;
    const originalRoute = route.raw;
    try {
      const context = await request<{
        store_id: string;
        catalog: number;
        asset_user: number;
      }>("/api/browse/assets", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ limit: 1 }),
      });
      if (!alive.current || latest.current.route !== originalRoute) return;
      const body = {
        selection_schema_version: 1,
        scope: "EXPLICIT_IDS",
        asset_ids: [route.assetId],
        page_cursor: null,
        page_limit: 1,
        query: {},
        expected_store_id: context.store_id,
        expected_catalog_revision: context.catalog,
        expected_asset_user_revision: context.asset_user,
      };
      await writes.write("/api/asset-selections", body, {
        kind: "ASSET_SELECTION",
        path: "/api/asset-selections",
        body,
        storeId: context.store_id,
        inputIdentityHash: await hash({
          scope: body.scope,
          asset_ids: body.asset_ids,
          page_cursor: null,
          page_limit: 1,
        }),
      });
    } catch (e) {
      fail(e);
    }
  }
  async function accept() {
    if (
      !album ||
      !selection?.snapshot_checksum ||
      selection.state !== "READY" ||
      selection.usage ||
      !acceptConfirmed ||
      !enabled ||
      writes.locked ||
      !readable ||
      !album.available_actions.accept.allowed
    )
      return;
    if (
      selection.context.store_id !== album.store_id ||
      (selection.selection_schema_version === 2 &&
        (operation !== "REMOVE" ||
          selection.album_id !== album.album_id ||
          selection.album_revision !== album.revision))
    ) {
      fail("选择用途或相册版本不一致，请从原相册重新准备移除选择。");
      return;
    }
    if (
      (albumController.nameDirty ||
        albumController.newNameDirty ||
        members.dirty) &&
      !window.confirm(
        "还有未保存的名称、顺序或尚未冻结的成员勾选。接受当前快照将离开此页并放弃这些草稿，是否继续？",
      )
    )
      return;
    const body = {
      member_batch_schema_version: 1,
      album_id: album.album_id,
      expected_album_revision: album.revision,
      selection_id: selection.selection_id,
      snapshot_checksum: selection.snapshot_checksum,
      expected_selection_revision: selection.revision,
      operation,
    };
    await writes.write(BATCHES, body, {
      path: BATCHES,
      kind: "BATCH",
      body,
      albumId: album.album_id,
      selectionId: selection.selection_id,
      storeId: album.store_id,
    });
  }
  async function cancel() {
    if (
      !selection ||
      writes.locked ||
      !selection.available_actions.cancel.allowed
    )
      return;
    const path =
      selection.selection_schema_version === 2
        ? `${ALBUMS}/${selection.album_id}/member-selections/${selection.selection_id}/cancel`
        : `/api/asset-selections/${selection.selection_id}/cancel`;
    const body = { expected_revision: selection.revision };
    await writes.write(path, body, {
      path,
      kind: "SELECTION_CANCEL",
      body,
      selectionId: selection.selection_id,
      albumId: selection.album_id,
      storeId: selection.context.store_id,
    });
  }
  return {
    selection:
      route.selectionId && selection?.selection_id === route.selectionId
        ? selection
        : null,
    selectionId,
    operation,
    acceptConfirmed,
    dirty,
    invalidate,
    refresh,
    acknowledge,
    prepareRemove,
    prepareAsset,
    accept,
    cancel,
    editOperation: (value: "ADD" | "REMOVE") => {
      setOperation(value);
      setDirty(true);
    },
    confirmAccept: (value: boolean) => {
      setAcceptConfirmed(value);
      setDirty(true);
    },
  };
}
export type ManualSelectionController = ReturnType<
  typeof useManualSelectionController
>;
