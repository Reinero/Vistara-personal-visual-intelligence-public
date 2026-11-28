import { useEffect, useRef, useState } from "react";
import { APIError, request } from "../../shared/api";
import { MANUAL_ALBUMS as ALBUMS } from "./manualRoute";
import type { ManualControllerContext } from "./manualControllerTypes";
import type { Recovery, Result, SafeBody } from "./manualRecovery";
import type { Album } from "./manualTypes";
import { useManualPagedRead, type ManualPage } from "./useManualPagedRead";

/** Owns album metadata, directory, target selection, and name/state mutations. */
export function useManualAlbumController({
  route,
  supported,
  enabled,
  dataKey,
  writes,
  fail,
  readAccepted,
}: ManualControllerContext) {
  const [album, setAlbum] = useState<Album | null>(null),
    [targetId, setTargetId] = useState("");
  const [name, setName] = useState(""),
    [newName, setNewName] = useState("");
  const [nameDirty, setNameDirty] = useState(false),
    [newNameDirty, setNewNameDirty] = useState(false),
    [targetDirty, setTargetDirty] = useState(false);
  const [archiveConfirmed, setArchiveConfirmed] = useState(false),
    [listState, setListState] = useState("ACTIVE");
  const [readable, setReadable] = useState(false),
    [reading, setReading] = useState(false);
  const activeId = route.albumId || (route.view === "source" ? targetId : null);
  const latest = useRef({ activeId, nameDirty });
  latest.current = { activeId, nameDirty };
  const alive = useRef(true),
    sequence = useRef(0),
    flight = useRef<{ id: string; ticket: number } | null>(null);
  const previous = useRef<{ raw: string; album: string | null } | null>(null);
  const directoryActive = route.view === "directory" || route.view === "source";
  const directory = useManualPagedRead<Album, ManualPage<Album>>({
    ownerKey: directoryActive
      ? `albums:${route.sourceId ? "ACTIVE" : listState}`
      : null,
    preservePrefix: false,
    readPage: (cursor, signal) =>
      request(
        `${ALBUMS}?state=${route.sourceId ? "ACTIVE" : listState}&limit=30${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
        { signal },
      ),
  });
  function invalidate() {
    sequence.current++;
    flight.current = null;
    setReading(false);
    setReadable(false);
    directory.invalidate();
  }
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      sequence.current++;
      flight.current = null;
    };
  }, []);
  async function refresh(id = latest.current.activeId, replaceDraft = false) {
    if (!id || !supported || flight.current?.id === id) return;
    const ticket = ++sequence.current;
    flight.current = { id, ticket };
    setReading(true);
    setReadable(false);
    try {
      const value = await request<Album>(`${ALBUMS}/${id}`);
      if (
        !alive.current ||
        ticket !== sequence.current ||
        latest.current.activeId !== id
      )
        return;
      if (value.album_id !== id || value.kind !== "MANUAL")
        throw new APIError(
          "MANUAL_CONTEXT_MISMATCH",
          "相册读取归属不一致",
          409,
        );
      setAlbum(value);
      if (replaceDraft || !latest.current.nameDirty) setName(value.name);
      setReadable(true);
      setArchiveConfirmed(false);
      readAccepted();
      return true;
    } catch (e) {
      if (alive.current && ticket === sequence.current) fail(e);
      return false;
    } finally {
      if (flight.current?.ticket === ticket) flight.current = null;
      if (alive.current && ticket === sequence.current) setReading(false);
    }
  }
  useEffect(() => {
    if (previous.current?.raw !== route.raw) {
      const sameAlbum = Boolean(
        route.albumId && previous.current?.album === route.albumId,
      );
      previous.current = { raw: route.raw, album: route.albumId };
      invalidate();
      setAlbum(null);
      setTargetId("");
      setTargetDirty(false);
      setArchiveConfirmed(false);
      setNewName("");
      setNewNameDirty(false);
      if (!sameAlbum) {
        setName("");
        setNameDirty(false);
        latest.current.nameDirty = false;
      }
      latest.current.activeId = route.albumId;
    }
    if (!supported) return;
    if (route.albumId) void refresh(route.albumId, !latest.current.nameDirty);
    else if (directoryActive) void directory.load();
  }, [route.raw, supported]);
  useEffect(() => {
    if (supported && directoryActive) void directory.load();
  }, [listState]);
  useEffect(() => {
    if (route.sourceId && targetId) void refresh(targetId, true);
  }, [targetId]);
  useEffect(() => {
    if (supported && !writes.locked && latest.current.activeId) void refresh();
  }, [enabled, dataKey]);
  useEffect(() => {
    if (!album?.active_batch_id || writes.locked || !latest.current.activeId)
      return;
    const timer = setInterval(() => void refresh(), 1800);
    return () => clearInterval(timer);
  }, [album?.active_batch_id, writes.locked]);
  function acknowledge(value: Result, recovery: Recovery) {
    const created = recovery.path === ALBUMS,
      ownsName = created || recovery.path.endsWith("/rename"),
      leaves = "batch_id" in value;
    const keepName = nameDirty && !ownsName && !leaves;
    setNameDirty(keepName);
    latest.current.nameDirty = keepName;
    setNewNameDirty(newNameDirty && !created && !leaves);
    setTargetDirty(false);
    setArchiveConfirmed(false);
    if ("kind" in value && value.kind === "MANUAL") {
      setAlbum(value);
      if (!keepName) setName(value.name);
      if (created) setNewName("");
      directory.upsert(value, (old) => old.album_id === value.album_id);
      latest.current.activeId = value.album_id;
      if (route.sourceId) setTargetId(value.album_id);
    }
  }
  const validName =
    Array.from(name.trim()).length > 0 && Array.from(name.trim()).length <= 100;
  const validNewName =
    Array.from(newName.trim()).length > 0 &&
    Array.from(newName.trim()).length <= 100;
  async function create() {
    if (!enabled || writes.locked || !validNewName) return;
    await writes.write(
      ALBUMS,
      { manual_album_schema_version: 1, name: newName },
      {
        path: ALBUMS,
        kind: "CREATE",
        needsName: true,
        body: { manual_album_schema_version: 1 },
      },
    );
  }
  async function change(action: "rename" | "archive" | "restore") {
    if (
      !album ||
      !readable ||
      writes.locked ||
      !album.available_actions[action].allowed ||
      !enabled
    )
      return;
    if (
      (action === "rename" && !validName) ||
      (action === "archive" && !archiveConfirmed)
    )
      return;
    const body: SafeBody = { expected_revision: album.revision };
    if (action === "rename") body.name = name;
    const path = `${ALBUMS}/${album.album_id}/${action}`;
    await writes.write(path, body, {
      path,
      kind: "ALBUM",
      albumId: album.album_id,
      storeId: album.store_id,
      needsName: action === "rename",
      body: { ...body, ...(action === "rename" ? { name: undefined } : {}) },
    });
  }
  return {
    album: activeId && album?.album_id === activeId ? album : null,
    targetId,
    name,
    newName,
    nameDirty,
    newNameDirty,
    archiveConfirmed,
    listState,
    validName,
    validNewName,
    readable,
    reading,
    dirty: nameDirty || newNameDirty || targetDirty,
    directory,
    refresh,
    invalidate,
    acknowledge,
    create,
    change,
    editName: (value: string) => {
      setName(value);
      setNameDirty(true);
    },
    editNewName: (value: string) => {
      setNewName(value);
      setNewNameDirty(true);
    },
    chooseTarget: (value: string) => {
      setTargetId(value);
      latest.current.activeId = value || null;
      setAlbum(null);
      setReadable(false);
      setTargetDirty(true);
    },
    confirmArchive: setArchiveConfirmed,
    filterDirectory: setListState,
  };
}
export type ManualAlbumController = ReturnType<typeof useManualAlbumController>;
