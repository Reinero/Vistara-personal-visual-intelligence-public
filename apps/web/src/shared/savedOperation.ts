import { mutate } from "./api";

export type WriteOutcome<M> =
  | { state: "SAVED" }
  | { state: "REFRESH_FAILED"; error: unknown }
  | { state: "UNKNOWN"; error: unknown; metadata: M }
  | { state: "REJECTED"; error: unknown };

/** One acknowledged-write boundary for pages. Never interpret a failed read as a failed write.
 * The shared api layer owns request hashes/keys; page metadata contains only safe recovery context.
 */
export async function savedOperation<T, M>(options: {
  path: string;
  body: object;
  storageKey: string;
  metadata: M;
  confirmed: (result: T) => void;
  refresh: (result: T) => Promise<boolean | void>;
  send?: (path: string, body: object) => Promise<T>;
}): Promise<WriteOutcome<M>> {
  const { path, body, storageKey, metadata, confirmed, refresh } = options;
  // Retrying cannot overwrite the original recovery identity with a newly typed, wrong body.
  const existing = sessionStorage.getItem("pvi.pending")
    ? sessionStorage.getItem(storageKey)
    : null;
  const recovery: M = existing ? JSON.parse(existing) : metadata;
  if (!existing) sessionStorage.setItem(storageKey, JSON.stringify(metadata));
  let result: T;
  try {
    result = await (options.send || mutate<T>)(path, body);
  } catch (error) {
    if (sessionStorage.getItem("pvi.pending"))
      return { state: "UNKNOWN", error, metadata: recovery };
    sessionStorage.removeItem(storageKey);
    return { state: "REJECTED", error };
  }
  sessionStorage.removeItem(storageKey);
  try {
    confirmed(result);
    if ((await refresh(result)) === false)
      return { state: "REFRESH_FAILED", error: new Error("结果刷新失败") };
    return { state: "SAVED" };
  } catch (error) {
    return { state: "REFRESH_FAILED", error };
  }
}
