import { useEffect, useRef, useState } from "react";
import { APIError } from "../../shared/api";

export type ManualPage<T> = { items: T[]; next_cursor: string | null };

/** One paging policy for manual album identities, directories, and batch results.
 * Owners supply and validate their own DTOs. This hook owns no business mutation.
 */
export function useManualPagedRead<T, P extends ManualPage<T>>({
  ownerKey,
  readPage,
  validatePage,
  preservePrefix = true,
}: {
  ownerKey: string | null;
  readPage: (cursor: string | null, signal: AbortSignal) => Promise<P>;
  validatePage?: (page: P, first: P) => void;
  preservePrefix?: boolean;
}) {
  const [items, setItems] = useState<T[]>([]),
    [next, setNext] = useState<string | null>(null);
  const [lastPage, setLastPage] = useState<P | null>(null),
    [lastCursor, setLastCursor] = useState<string | null>(null);
  const [busy, setBusy] = useState(false),
    [error, setError] = useState(""),
    [loaded, setLoaded] = useState(false);
  const alive = useRef(true),
    generation = useRef(0),
    flight = useRef<{ token: number; controller: AbortController } | null>(
      null,
    );
  const queued = useRef(false),
    rows = useRef(items),
    dataOwner = useRef(ownerKey);
  const options = useRef({ ownerKey, readPage, validatePage, preservePrefix });
  options.current = { ownerKey, readPage, validatePage, preservePrefix };
  rows.current = items;
  const reload = useRef<() => void>(() => {});
  function cancel() {
    generation.current++;
    flight.current?.controller.abort();
    flight.current = null;
    queued.current = false;
    setBusy(false);
  }
  function invalidate(clear = false) {
    cancel();
    setLastPage(null);
    if (clear) {
      rows.current = [];
      setItems([]);
      setNext(null);
      setLastCursor(null);
      setError("");
      setLoaded(false);
      dataOwner.current = options.current.ownerKey;
    }
  }
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      generation.current++;
      flight.current?.controller.abort();
      flight.current = null;
      queued.current = false;
    };
  }, []);
  useEffect(() => {
    invalidate(true);
  }, [ownerKey]);
  async function load(cursor: string | null = null) {
    const config = options.current;
    if (!config.ownerKey) return;
    if (flight.current) {
      if (!cursor) queued.current = true;
      return;
    }
    const token = ++generation.current,
      controller = new AbortController();
    flight.current = { token, controller };
    setBusy(true);
    setError("");
    const current = () =>
      alive.current &&
      generation.current === token &&
      options.current.ownerKey === config.ownerKey;
    const retained = !cursor && config.preservePrefix ? rows.current.length : 0;
    try {
      let at = cursor,
        page = await config.readPage(at, controller.signal);
      const first = page;
      config.validatePage?.(page, first);
      const collected = [...page.items];
      while (!cursor && page.next_cursor && collected.length < retained) {
        if (!current()) return;
        at = page.next_cursor;
        page = await config.readPage(at, controller.signal);
        config.validatePage?.(page, first);
        collected.push(...page.items);
      }
      if (!current() || (cursor && queued.current)) return;
      dataOwner.current = config.ownerKey;
      setItems((old) => (cursor ? [...old, ...collected] : collected));
      setNext(page.next_cursor);
      setLastPage(page);
      setLastCursor(at);
      setLoaded(true);
      return true;
    } catch (e) {
      if (!current()) return;
      setError((e as Error).message);
      setLastPage(null);
      if (e instanceof APIError && e.code === "CURSOR_STALE") setNext(null);
      return false;
    } finally {
      if (flight.current?.token === token) {
        flight.current = null;
        if (alive.current && queued.current) {
          queued.current = false;
          reload.current();
        } else if (alive.current) setBusy(false);
      }
    }
  }
  reload.current = () => {
    void load();
  };
  return {
    items: ownerKey && dataOwner.current === ownerKey ? items : [],
    next: ownerKey && dataOwner.current === ownerKey ? next : null,
    lastPage: ownerKey && dataOwner.current === ownerKey ? lastPage : null,
    lastCursor: ownerKey && dataOwner.current === ownerKey ? lastCursor : null,
    busy,
    error: dataOwner.current === ownerKey ? error : "",
    loaded: Boolean(ownerKey && dataOwner.current === ownerKey && loaded),
    load,
    invalidate,
    cancel,
    reject: (message: string) => {
      setError(message);
      setLastPage(null);
    },
    upsert: (item: T, same: (old: T) => boolean) => {
      dataOwner.current = options.current.ownerKey;
      setItems((old) =>
        old.some(same)
          ? old.map((value) => (same(value) ? item : value))
          : [item, ...old],
      );
    },
  };
}
