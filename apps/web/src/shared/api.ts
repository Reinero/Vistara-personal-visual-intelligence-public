export class APIError extends Error {
  httpResponse = false;
  constructor(
    public code: string,
    message: string,
    public status = 0,
  ) {
    super(message);
  }
}
let token = "";
let sessionRevision = 0;
const sessionListeners = new Set<() => void>();
export function subscribeSessionRevision(listener: () => void): () => void {
  sessionListeners.add(listener);
  return () => {
    sessionListeners.delete(listener);
  };
}
export function getSessionRevision() {
  return sessionRevision;
}
export function setToken(value: string) {
  if (value === token) return;
  token = value;
  sessionRevision++;
  for (const listener of sessionListeners) listener();
}
export function importLibraryFromURL(
  pathname: string,
  search: string,
): string | null {
  if (pathname !== "/imports") return null;
  const ids = new URLSearchParams(search).getAll("library_id");
  if (
    ids.length !== 1 ||
    !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(
      ids[0],
    )
  )
    return null;
  return ids[0].toLowerCase();
}
export function sessionFromURL(): string {
  const found =
    new URLSearchParams(window.location.hash.slice(1)).get("token") || "";
  if (found) {
    const library = importLibraryFromURL(
      window.location.pathname,
      window.location.search,
    );
    history.replaceState(
      null,
      "",
      window.location.pathname + (library ? "?library_id=" + library : ""),
    );
  }
  return found;
}
export async function request<T>(
  path: string,
  options: RequestInit = {},
): Promise<T> {
  const revision = getSessionRevision();
  let response: Response;
  try {
    response = await fetch(path, {
      ...options,
      headers: { Authorization: `Bearer ${token}`, ...options.headers },
    });
  } catch {
    if (revision !== getSessionRevision())
      throw new APIError("STALE_SESSION", "忽略旧会话响应");
    throw new APIError(
      "CONNECTION_LOST",
      "连接中断；修改操作的结果可能尚未确认",
    );
  }
  if (revision !== getSessionRevision())
    throw new APIError("STALE_SESSION", "忽略旧会话响应");
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    if (revision !== getSessionRevision())
      throw new APIError("STALE_SESSION", "忽略旧会话错误");
    const error = new APIError(
      body.error?.code || "REQUEST_FAILED",
      body.error?.message || "请求失败",
      response.status,
    );
    error.httpResponse = true;
    throw error;
  }
  const result = await response.json();
  if (revision !== getSessionRevision())
    throw new APIError("STALE_SESSION", "忽略旧会话响应");
  return result;
}
export type MediaDescription = {
  asset_id: string;
  file_id: string;
  variant: string;
  width: number;
  height: number;
  format: string;
};

async function mediaResponse(
  path: string,
  signal: AbortSignal,
  expected?: MediaDescription,
  method = "GET",
): Promise<Response> {
  const revision = getSessionRevision();
  const response = await fetch(path, {
    signal,
    method,
    headers: { Authorization: `Bearer ${token}` },
  });
  if (revision !== getSessionRevision())
    throw new APIError("STALE_SESSION", "忽略旧会话图片");
  if (!response.ok) {
    const error = await response.json().catch(() => null);
    if (revision !== getSessionRevision())
      throw new APIError("STALE_SESSION", "忽略旧会话图片");
    throw new APIError(
      error?.error?.code || "IMAGE_UNAVAILABLE",
      "图片暂不可用",
      response.status,
    );
  }
  if (expected) {
    let metadata: Record<string, unknown>;
    try {
      metadata = JSON.parse(response.headers.get("X-PVI-Media") || "null");
    } catch {
      throw new APIError("MEDIA_DESCRIPTION_INVALID", "媒体描述无效", 409);
    }
    const dimensionsMatch =
      metadata &&
      ((metadata.width === expected.width &&
        metadata.height === expected.height) ||
        (expected.variant === "original" &&
          metadata.width === expected.height &&
          metadata.height === expected.width));
    if (
      !dimensionsMatch ||
      Object.entries(expected).some(
        ([key, value]) =>
          !["width", "height"].includes(key) && metadata[key] !== value,
      )
    )
      throw new APIError(
        "MEDIA_DESCRIPTION_INVALID",
        "媒体身份或尺寸已变化",
        409,
      );
  }
  return response;
}

export async function checkImage(
  path: string,
  signal: AbortSignal,
  expected: MediaDescription,
): Promise<void> {
  await mediaResponse(path, signal, expected, "HEAD");
}

export async function mediaBlob(
  path: string,
  signal: AbortSignal,
  expected?: MediaDescription,
  maximumBytes?: number,
): Promise<Blob> {
  if (
    maximumBytes !== undefined &&
    (!Number.isSafeInteger(maximumBytes) || maximumBytes <= 0)
  )
    throw new APIError("MEDIA_RESOURCE_LIMIT", "媒体压缩预算无效", 409);
  const revision = getSessionRevision();
  const response = await mediaResponse(path, signal, expected);
  const declared = Number(response.headers.get("content-length"));
  if (maximumBytes !== undefined && declared > maximumBytes) {
    await response.body?.cancel();
    throw new APIError("MEDIA_RESOURCE_LIMIT", "媒体超过压缩缓存预算", 409);
  }
  let blob: Blob;
  if (maximumBytes !== undefined && response.body) {
    const reader = response.body.getReader(),
      chunks: BlobPart[] = [];
    let size = 0;
    const cancel = () => {
      void reader.cancel().catch(() => {});
    };
    signal.addEventListener("abort", cancel, { once: true });
    try {
      while (true) {
        if (signal.aborted) {
          await reader.cancel();
          throw new APIError("MEDIA_CANCELLED", "媒体请求已取消");
        }
        if (revision !== getSessionRevision()) {
          await reader.cancel();
          throw new APIError("STALE_SESSION", "忽略旧会话图片");
        }
        const part = await reader.read();
        if (signal.aborted)
          throw new APIError("MEDIA_CANCELLED", "媒体请求已取消");
        if (part.done) break;
        size += part.value.byteLength;
        if (size > maximumBytes) {
          await reader.cancel();
          throw new APIError(
            "MEDIA_RESOURCE_LIMIT",
            "媒体超过压缩缓存预算",
            409,
          );
        }
        chunks.push(part.value as BlobPart);
      }
    } finally {
      signal.removeEventListener("abort", cancel);
      reader.releaseLock();
    }
    blob = new Blob(chunks, {
      type: response.headers.get("content-type") || "application/octet-stream",
    });
  } else blob = await response.blob();
  if (signal.aborted) throw new APIError("MEDIA_CANCELLED", "媒体请求已取消");
  if (revision !== getSessionRevision())
    throw new APIError("STALE_SESSION", "忽略旧会话图片");
  if (maximumBytes !== undefined && blob.size > maximumBytes)
    throw new APIError("MEDIA_RESOURCE_LIMIT", "媒体超过压缩缓存预算", 409);
  return blob;
}

export async function imageBlob(
  path: string,
  signal: AbortSignal,
  expected?: MediaDescription,
): Promise<string> {
  return URL.createObjectURL(await mediaBlob(path, signal, expected));
}
export async function mutate<T>(
  path: string,
  payload: object = {},
  validate?: (result: T) => void | Promise<void>,
  onIntent?: (intent: {
    method: string;
    path: string;
    idempotency_key: string;
    request_hash: string;
  }) => void,
  replay?: { key: string; confirmedRejection: (error: APIError) => boolean },
): Promise<T> {
  const revision = getSessionRevision();
  const serialized = canonical(payload);
  const bytes = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(serialized),
  );
  const digest = Array.from(new Uint8Array(bytes), (b) =>
    b.toString(16).padStart(2, "0"),
  ).join("");
  if (revision !== getSessionRevision())
    throw new APIError("STALE_SESSION", "忽略旧会话修改");
  const saved = sessionStorage.getItem("pvi.pending");
  const pending = saved ? JSON.parse(saved) : null;
  if (
    (pending && (pending.path !== path || pending.request_hash !== digest)) ||
    (replay && pending?.idempotency_key !== replay.key)
  )
    throw new APIError(
      "UNCONFIRMED_OPERATION",
      "请先查证上一次修改的结果，或保留原输入重试",
    );
  const key = pending?.idempotency_key || crypto.randomUUID();
  sessionStorage.setItem(
    "pvi.pending",
    JSON.stringify({
      method: "POST",
      path,
      idempotency_key: key,
      request_hash: digest,
    }),
  );
  const owns = () => {
    const current = sessionStorage.getItem("pvi.pending");
    if (!current) return true;
    try {
      const p = JSON.parse(current);
      return (
        p.method === "POST" &&
        p.path === path &&
        p.idempotency_key === key &&
        p.request_hash === digest
      );
    } catch {
      return false;
    }
  };
  onIntent?.({
    method: "POST",
    path,
    idempotency_key: key,
    request_hash: digest,
  });
  let result: T;
  try {
    result = await request<T>(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "Idempotency-Key": key },
      body: serialized,
    });
  } catch (e) {
    if (
      e instanceof APIError &&
      e.status >= 400 &&
      e.status < 500 &&
      (!replay || replay.confirmedRejection(e)) &&
      owns()
    )
      sessionStorage.removeItem("pvi.pending");
    throw e;
  }
  // A success-shaped response is not acknowledged until its owner verifies it.
  // Validation errors must retain the original key even if expressed as HTTP 409.
  await validate?.(result);
  if (!owns())
    throw new APIError(
      "PENDING_OPERATION_CHANGED",
      "另一操作正在等待确认；保留其原始请求",
      409,
    );
  sessionStorage.removeItem("pvi.pending");
  return result;
}
export function isUserAliasPath(path: unknown): boolean {
  return (
    typeof path === "string" &&
    /^\/api\/tags\/user-aliases(?:\/[^/]+\/retract)?$/.test(path)
  );
}

export async function resolvePending<T = unknown>(
  validate?: (value: T) => void,
  expectedKey?: string,
) {
  const pending = sessionStorage.getItem("pvi.pending");
  if (!pending) return { state: "NONE" };
  const { method, path, idempotency_key } = JSON.parse(pending);
  if (expectedKey && expectedKey !== idempotency_key)
    throw new APIError(
      "PENDING_OPERATION_CHANGED",
      "待确认操作已变化，请重新打开别名管理",
    );
  if (isUserAliasPath(path) && (!validate || !expectedKey))
    throw new APIError(
      "ALIAS_RECOVERY_REQUIRED",
      "请在图库的别名管理中查证该操作",
    );
  const result = await request<{ state: string; result?: T }>(
    "/api/operations/resolve",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ method, path, idempotency_key }),
    },
  );
  if (result.state === "FOUND") {
    validate?.(result.result as T);
    if (sessionStorage.getItem("pvi.pending") === pending)
      sessionStorage.removeItem("pvi.pending");
    else if (expectedKey)
      throw new APIError(
        "PENDING_OPERATION_CHANGED",
        "待确认操作已变化，请重新打开别名管理",
      );
  }
  return result;
}
export function canonical(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value !== null && typeof value === "object")
    return `{${Object.keys(value)
      .sort()
      .map(
        (k) =>
          `${JSON.stringify(k)}:${canonical((value as Record<string, unknown>)[k])}`,
      )
      .join(",")}}`;
  return JSON.stringify(value);
}
export type Library = {
  library_id: string;
  display_name: string;
  root: string;
  enabled: boolean;
  revision: number;
};
export type Asset = {
  asset_id: string;
  display_name: string;
  width: number;
  height: number;
  format: string;
  imported_at: string;
  index_state: string;
  hidden: boolean;
};
export type Detail = Asset & {
  sha256: string;
  files: { file_id: string; normalized_path: string; status: string }[];
};
export type Job = {
  kind: string;
  job_id: string;
  state: string;
  stage: string;
  library_id: string;
  checkpoint: Record<string, number>;
  stages: { name: string; state: string }[];
  error: { code: string; message: string } | null;
  cancel_requested: boolean;
  available_actions: {
    cancel: { allowed: boolean };
    retry: { allowed: boolean };
  };
};
