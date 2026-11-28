export const MANUAL_ALBUMS = "/api/manual-albums";
export const MANUAL_BATCHES = "/api/manual-member-batches";

export type ManualRoute = {
  raw: string;
  view: "directory" | "album" | "source" | "asset" | "batch-history" | "batch";
  albumId: string | null;
  batchId: string | null;
  sourceId: string | null;
  assetId: string | null;
  memberSelectionId: string | null;
  selectionId: string | null;
};

export function parseManualRoute(raw: string): ManualRoute {
  const parts = raw.split("/");
  const batchView = parts[0] === "manual-member-batches";
  const batchId = batchView ? parts[1] || null : null;
  const albumId =
    !batchView && parts[1] && !["select", "asset"].includes(parts[1])
      ? parts[1]
      : null;
  const sourceId =
    !batchView && parts[1] === "select" ? parts[2] || null : null;
  const assetId = !batchView && parts[1] === "asset" ? parts[2] || null : null;
  const memberSelectionId =
    albumId && parts[2] === "selection" ? parts[3] || null : null;
  const view = batchView
    ? batchId
      ? "batch"
      : "batch-history"
    : albumId
      ? "album"
      : sourceId
        ? "source"
        : assetId
          ? "asset"
          : "directory";
  return {
    raw,
    view,
    albumId,
    batchId,
    sourceId,
    assetId,
    memberSelectionId,
    selectionId: sourceId || memberSelectionId,
  };
}

export type ManualAlbumsPageProps = {
  continuous?: boolean;
  layered?: boolean;
  route: string;
  supported: boolean;
  enabled: boolean;
  selectorV2: boolean;
  dataKey: string;
  navigate: (path: string) => void;
  guard: (fn: (() => boolean) | null) => void;
  onError: (e: unknown) => void;
};
