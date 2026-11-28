import { useEffect, useRef, useState } from "react";
import { APIError } from "../../shared/api";
import {
  MANUAL_ALBUMS,
  parseManualRoute,
  type ManualAlbumsPageProps,
} from "./manualRoute";
import type { Recovery, Result } from "./manualRecovery";
import { useManualWrites } from "./useManualWrites";
import { useManualAlbumController } from "./useManualAlbumController";
import { useManualMembersController } from "./useManualMembersController";
import { useManualSelectionController } from "./useManualSelectionController";
import { useManualBatchController } from "./useManualBatchController";
import { useManualNavigationGuard } from "./useManualNavigationGuard";
import { useManualPreview } from "./useManualPreview";

/** Composition only: shared write recovery, explicit receipt dispatch, and navigation.
 * Lists/entities/paging/drafts remain with their domain controller.
 */
export function useManualWorkspace(props: ManualAlbumsPageProps) {
  const route = parseManualRoute(props.route);
  const [error, setError] = useState(""),
    [reentryName, setReentryName] = useState("");
  const afterFocus = useRef<HTMLParagraphElement>(null);
  const ports = useRef<{
    invalidate: () => void;
    acknowledge: (value: Result, recovery: Recovery) => void;
    refresh: (value: Result, recovery: Recovery) => Promise<boolean | void>;
  } | null>(null);
  function fail(e: unknown) {
    if (typeof e === "string") {
      setError(e);
      return;
    }
    if (e instanceof APIError && e.code === "STALE_SESSION") return;
    setError(`${(e as APIError).code || "ERROR"} · ${(e as Error).message}`);
    if (e instanceof APIError && [401, 403].includes(e.status))
      props.onError(e);
  }
  const writes = useManualWrites({
    invalidate: () => ports.current?.invalidate(),
    acknowledged: (value, recovery) =>
      ports.current?.acknowledge(value, recovery),
    refresh: async (value, recovery) => ports.current?.refresh(value, recovery),
    onError: props.onError,
  });
  const context = {
    route,
    supported: props.supported,
    enabled: props.enabled,
    dataKey: props.dataKey,
    writes,
    fail,
    readAccepted: () => {
      setError("");
      writes.readRecovered();
    },
  };
  const album = useManualAlbumController(context);
  const members = useManualMembersController({
    ...context,
    albumController: album,
  });
  const selection = useManualSelectionController({
    ...context,
    selectorV2: props.selectorV2,
    albumController: album,
    members,
  });
  const batch = useManualBatchController(context);
  const preview = useManualPreview({
    album: album.album,
    members: members.members,
    allowed: Boolean(
      members.showImages &&
      route.albumId &&
      album.album?.album_id === route.albumId,
    ),
    route: route.raw,
    dataKey: props.dataKey,
    onError: (e) => {
      fail(e);
      members.reject("预览资格需要重新核验，请刷新相册版本和成员。");
    },
    fallbackFocus: () => afterFocus.current?.focus(),
  });
  const go = useManualNavigationGuard({
    retainedPreviewRoute: preview.detail && route.albumId ? `/${route.raw}` : null,
    dirty: album.dirty || members.dirty || selection.dirty,
    writes,
    guard: props.guard,
    navigate: props.navigate,
  });
  ports.current = {
    invalidate() {
      album.invalidate();
      members.invalidate();
      selection.invalidate();
      batch.invalidate();
    },
    acknowledge(value, recovery) {
      album.acknowledge(value, recovery);
      members.acknowledge(value, recovery);
      selection.acknowledge(value, recovery);
      batch.acknowledge(value, recovery);
      setReentryName("");
      if ("batch_id" in value)
        props.navigate(`manual-member-batches/${value.batch_id}`);
      else if ("selection_id" in value) {
        if (value.selection_schema_version === 2)
          props.navigate(
            `manual-albums/${value.album_id}/selection/${value.selection_id}`,
          );
        else if (!route.sourceId)
          props.navigate(`manual-albums/select/${value.selection_id}`);
      } else if (!route.sourceId)
        props.navigate(`manual-albums/${value.album_id}`);
      afterFocus.current?.focus();
    },
    async refresh(value, recovery) {
      if ("batch_id" in value) return batch.refresh(value.batch_id);
      if ("selection_id" in value) {
        await selection.refresh(value.selection_id);
        if (value.selection_schema_version === 2 && value.album_id)
          return album.refresh(value.album_id);
        return;
      }
      return album.refresh(
        value.album_id,
        recovery.path === MANUAL_ALBUMS || recovery.path.endsWith("/rename"),
      );
    },
  };
  useEffect(() => {
    setError("");
  }, [route.raw]);
  return {
    route,
    album,
    members,
    selection,
    batch,
    preview,
    writes,
    go,
    fail,
    error,
    afterFocus,
    reentryName,
    editReentry: setReentryName,
  };
}
