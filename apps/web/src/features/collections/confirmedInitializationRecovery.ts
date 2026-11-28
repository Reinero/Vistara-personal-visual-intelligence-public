import { APIError, canonical } from "../../shared/api";
export const PATH = "/api/tags/projections/rebuild";
export const BOX = "pvi.confirmed-initialization";
export type Context = {
  store_id: string;
  catalog_revision: number;
  taxonomy_revision: number;
  source_registry_revision: number;
  activation_revision: number;
  active_source_set_id: string | null;
  legacy_profile_id: string | null;
  expected_projection_id: string | null;
  capability_revision: number;
};
export type Body = {
  initialization_schema_version: 1;
  mode: "CONFIRMED_ONLY";
  expected_context: Context;
  context_checksum: string;
};
export type Result = {
  initialization_schema_version: 1;
  store_id: string;
  mode: "CONFIRMED_ONLY";
  request_hash: string;
  context_checksum: string;
  outcome: "QUEUED" | "REUSED" | "NO_CHANGE";
  build_id: string | null;
  job_id: string | null;
  target_source_set_id: null;
  projection_id: string | null;
};
export type InitReadiness = {
  initialization_schema_version: 1;
  store_id: string;
  mode: string;
  status: string;
  projection_format: number | null;
  current: boolean;
  projection_id: string | null;
  context: Context;
  context_checksum: string;
  available_actions: {
    prepare_confirmed: { allowed: boolean; reason_code: string | null };
  };
  build: {
    build_id: string;
    job_id: string;
    state: string;
    projection_id: string | null;
    is_current: boolean;
    context_checksum: string;
    error?: { code: string; message: string } | null;
    checkpoint: { processed?: number; total?: number };
  } | null;
};
export type Recovery = {
  store_id: string;
  body: Body | null;
  result?: Result;
  observed?: { build_id: string; job_id: string; context_checksum: string };
  route: string;
  tab_id?: string;
  draft_id?: string;
  session_revision?: number;
  method?: "POST";
  path?: string;
  idempotency_key?: string;
  request_hash?: string;
  control?: {
    path: string;
    job_id: string;
    request_hash: string;
    idempotency_key?: string;
  };
};
export function parseInitRecovery(raw: string | null): Recovery | null {
  try {
    const r = JSON.parse(raw || "null");
    if (
      !r ||
      typeof r.store_id !== "string" ||
      !r.store_id ||
      typeof r.route !== "string" ||
      !/^albums(?:\/[^/]+)?$/.test(r.route) ||
      Object.keys(r).some(
        (k) =>
          ![
            "store_id",
            "body",
            "result",
            "route",
            "control",
            "method",
            "path",
            "idempotency_key",
            "request_hash",
            "tab_id",
            "draft_id",
            "session_revision",
            "observed",
          ].includes(k),
      )
    )
      return null;
    if (
      (r.method !== undefined && r.method !== "POST") ||
      (r.path !== undefined && r.path !== PATH)
    )
      return null;
    const b = r.body;
    if (b) {
      const keys = [
        "store_id",
        "catalog_revision",
        "taxonomy_revision",
        "source_registry_revision",
        "activation_revision",
        "active_source_set_id",
        "legacy_profile_id",
        "expected_projection_id",
        "capability_revision",
      ];
      const ctx = b.expected_context;
      if (
        Object.keys(b).sort().join() !==
          [
            "initialization_schema_version",
            "mode",
            "expected_context",
            "context_checksum",
          ]
            .sort()
            .join() ||
        b.initialization_schema_version !== 1 ||
        b.mode !== "CONFIRMED_ONLY" ||
        !ctx ||
        Object.keys(ctx).sort().join() !== keys.sort().join() ||
        ctx.store_id !== r.store_id ||
        !/^[a-f0-9]{64}$/.test(b.context_checksum) ||
        keys
          .filter((k) => k.endsWith("revision"))
          .some((k) => !Number.isSafeInteger(ctx[k]) || ctx[k] < 0) ||
        [
          "active_source_set_id",
          "legacy_profile_id",
          "expected_projection_id",
        ].some((k) => ctx[k] !== null && typeof ctx[k] !== "string")
      )
        r.body = null;
    }
    if (
      r.control &&
      (typeof r.control.job_id !== "string" ||
        !/^[A-Za-z0-9_-]+$/.test(r.control.job_id) ||
        r.control.path !== `/api/jobs/${r.control.job_id}/cancel` ||
        Object.keys(r.control).some(
          (k) =>
            !["path", "job_id", "request_hash", "idempotency_key"].includes(k),
        ))
    )
      return null;
    if (
      r.observed &&
      (Object.keys(r.observed).sort().join() !==
        "build_id,context_checksum,job_id" ||
        typeof r.observed.build_id !== "string" ||
        !r.observed.build_id ||
        typeof r.observed.job_id !== "string" ||
        !r.observed.job_id ||
        !/^[a-f0-9]{64}$/.test(r.observed.context_checksum))
    )
      delete r.observed;
    if (r.result) {
      try {
        validate(r.result, r.store_id, r.request_hash || "", r.body);
      } catch {
        delete r.result;
      }
    }
    return r as Recovery;
  } catch {
    return null;
  }
}
export function stored() {
  return parseInitRecovery(sessionStorage.getItem(BOX));
}
export function pending(): {
  path: string;
  method: string;
  idempotency_key: string;
  request_hash: string;
} | null {
  try {
    const v = JSON.parse(sessionStorage.getItem("pvi.pending") || "null");
    return v &&
      v.method === "POST" &&
      typeof v.path === "string" &&
      typeof v.idempotency_key === "string" &&
      /^[a-f0-9]{64}$/.test(v.request_hash)
      ? v
      : null;
  } catch {
    return null;
  }
}
export async function hash(body: object) {
  const bytes = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(canonical(body)),
  );
  return Array.from(new Uint8Array(bytes), (b) =>
    b.toString(16).padStart(2, "0"),
  ).join("");
}
export function validate(
  value: Result,
  store: string,
  digest: string,
  body?: Body | null,
) {
  if (
    value.initialization_schema_version !== 1 ||
    value.store_id !== store ||
    value.mode !== "CONFIRMED_ONLY" ||
    value.target_source_set_id !== null ||
    value.request_hash !== digest ||
    !/^[a-f0-9]{64}$/.test(value.context_checksum) ||
    (body && value.context_checksum !== body.context_checksum) ||
    !["QUEUED", "REUSED", "NO_CHANGE"].includes(value.outcome) ||
    (value.outcome === "NO_CHANGE"
      ? value.job_id !== null ||
        value.build_id !== null ||
        typeof value.projection_id !== "string" ||
        !value.projection_id
      : typeof value.job_id !== "string" ||
        !value.job_id ||
        typeof value.build_id !== "string" ||
        !value.build_id)
  )
    throw new APIError(
      "INIT_RECEIPT_MISMATCH",
      "初始化回执不匹配，请保留原请求查证",
      409,
    );
}
export function validateInitReadiness(
  v: InitReadiness,
  build: string | null | undefined,
  known?: Result,
  store?: string,
) {
  if (
    !v ||
    v.initialization_schema_version !== 1 ||
    typeof v.store_id !== "string" ||
    !v.store_id ||
    v.store_id !== v.context?.store_id ||
    (store && store !== v.store_id) ||
    typeof v.current !== "boolean" ||
    typeof v.available_actions?.prepare_confirmed?.allowed !== "boolean" ||
    (v.current &&
      (v.projection_format !== 3 ||
        typeof v.projection_id !== "string" ||
        !v.projection_id))
  )
    throw new APIError(
      "INIT_CONTEXT_MISMATCH",
      "初始化读取归属或就绪字段不一致",
      409,
    );
  if (
    (build &&
      (!v.build ||
        v.build.build_id !== build ||
        typeof v.build.job_id !== "string")) ||
    (known?.build_id &&
      (!v.build ||
        v.build.build_id !== known.build_id ||
        v.build.job_id !== known.job_id ||
        v.build.context_checksum !== known.context_checksum))
  )
    throw new APIError("INIT_BUILD_MISMATCH", "构建回执关联不一致", 409);
}

/** Only an actual HTTP 4xx is proof of rejection. A local receipt-validator
 * APIError(409) or transport failure must keep the original intent. */
export function definitivelyRejected(error: unknown): boolean {
  return (
    error instanceof APIError &&
    error.httpResponse &&
    error.status >= 400 &&
    error.status < 500
  );
}

export function hasInitializationLookup(
  p: { path: string } | null,
  recovery: Recovery | null,
): boolean {
  return Boolean(
    (p && (p.path === PATH || p.path === recovery?.control?.path)) ||
    (!recovery?.result && recovery?.idempotency_key) ||
    recovery?.control?.idempotency_key,
  );
}
