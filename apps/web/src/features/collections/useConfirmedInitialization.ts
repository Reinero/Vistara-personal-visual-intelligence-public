import { useEffect, useRef, useState } from "react";
import {
  APIError,
  getSessionRevision,
  mutate,
  request,
} from "../../shared/api";
import {
  PATH,
  BOX,
  stored,
  pending,
  hash,
  validate,
  validateInitReadiness,
  definitivelyRejected,
  hasInitializationLookup,
} from "./confirmedInitializationRecovery";
import type {
  Body,
  Result,
  Recovery,
  InitReadiness,
} from "./confirmedInitializationRecovery";
export function useConfirmedInitialization({
  active,
  enabled,
  supported,
  dataKey,
  route,
  onError,
  onReady,
  onIdentityChanged,
}: {
  active: boolean;
  enabled: boolean;
  supported: boolean;
  dataKey: string;
  route: string;
  onError: (e: unknown) => void;
  onReady: () => void;
  onIdentityChanged?: () => void;
}) {
  const [value, setValue] = useState<InitReadiness | null>(null);
  const [recovery, setRecovery] = useState<Recovery | null>(stored);
  const [error, setError] = useState(""),
    [notice, setNotice] = useState("");
  const [reading, setReading] = useState(false),
    [busy, setBusy] = useState(false),
    [unsupported, setUnsupported] = useState(false);
  const alive = useRef(true),
    epoch = useRef(0),
    flight = useRef(false),
    writeFlight = useRef(false);
  const latest = useRef({
    active,
    enabled,
    supported,
    dataKey,
    route,
    onError,
    onReady,
    onIdentityChanged,
    recovery,
  });
  latest.current = {
    active,
    enabled,
    supported,
    dataKey,
    route,
    onError,
    onReady,
    onIdentityChanged,
    recovery,
  };
  const tabId = useRef(crypto.randomUUID());
  const draftId = useRef(crypto.randomUUID());
  const storeIdentity = useRef<string | null>(null);
  const verified = useRef<string | null>(null);
  const session = getSessionRevision();
  const p = pending();
  const ownsPending = Boolean(
    p &&
    ((p.path === PATH &&
      p.request_hash === recovery?.request_hash &&
      p.idempotency_key === recovery?.idempotency_key) ||
      (p.path === recovery?.control?.path &&
        p.request_hash === recovery?.control?.request_hash &&
        p.idempotency_key === recovery?.control?.idempotency_key)),
  );
  const foreign = Boolean(
    sessionStorage.getItem("pvi.pending") && !ownsPending,
  );
  function save(r: Recovery) {
    if (r.body || r.result || r.idempotency_key)
      r = { ...r, method: "POST", path: PATH };
    r = {
      ...r,
      tab_id: r.tab_id || tabId.current,
      draft_id: r.draft_id || draftId.current,
      session_revision: r.session_revision ?? getSessionRevision(),
    };
    sessionStorage.setItem(BOX, JSON.stringify(r));
    setRecovery(r);
  }
  function fail(e: unknown) {
    if (e instanceof APIError && e.code === "STALE_SESSION") return;
    setError((e as Error).message);
    if (e instanceof APIError && [401, 403].includes(e.status)) {
      setValue(null);
      latest.current.onError(e);
    }
  }
  async function refresh(bid?: string | null) {
    const args = latest.current;
    if (!args.active || !args.enabled || !args.supported || flight.current)
      return;
    flight.current = true;
    const ticket = ++epoch.current,
      revision = getSessionRevision(),
      key = args.dataKey;
    setReading(true);
    try {
      const build =
        bid === undefined
          ? args.recovery?.result?.build_id || args.recovery?.observed?.build_id
          : bid;
      const v = await request<InitReadiness>(
        `/api/tags/projections/readiness${build ? `?build_id=${encodeURIComponent(build)}` : ""}`,
      );
      if (
        !alive.current ||
        ticket !== epoch.current ||
        revision !== getSessionRevision() ||
        !latest.current.active ||
        latest.current.dataKey !== key
      )
        return;
      if (
        (storeIdentity.current && v.store_id !== storeIdentity.current) ||
        (args.recovery && args.recovery.store_id !== v.store_id)
      ) {
        args.onIdentityChanged?.();
        if (!sessionStorage.getItem("pvi.pending")) {
          sessionStorage.removeItem(BOX);
          setRecovery(null);
          storeIdentity.current = v.store_id;
        }
        throw new APIError(
          "INIT_CONTEXT_MISMATCH",
          "图库身份已变化，旧草稿已移除；未决请求请回原库查证",
          409,
        );
      }
      validateInitReadiness(
        v,
        build,
        args.recovery?.result,
        args.recovery?.store_id,
      );
      if (
        args.recovery?.observed &&
        v.build &&
        (v.build.job_id !== args.recovery.observed.job_id ||
          v.build.context_checksum !== args.recovery.observed.context_checksum)
      )
        throw new APIError("INIT_BUILD_MISMATCH", "已观察任务归属变化", 409);
      if (
        v.build &&
        !writeFlight.current &&
        !sessionStorage.getItem("pvi.pending") &&
        args.recovery === latest.current.recovery &&
        !args.recovery?.result &&
        !args.recovery?.idempotency_key &&
        !args.recovery?.observed
      ) {
        save({
          store_id: v.store_id,
          body: null,
          route: args.route,
          observed: {
            build_id: v.build.build_id,
            job_id: v.build.job_id,
            context_checksum: v.build.context_checksum,
          },
        });
      }
      storeIdentity.current = v.store_id;
      setValue(v);
      setError("");
      setUnsupported(false);
      if (v.current && v.mode === "NO_ACTIVE_SOURCE") {
        setNotice(
          v.build && !v.build.is_current
            ? "当前索引已由其他任务更新，请重新预览。"
            : "仅人工标签索引已就绪；请选择范围后重新预览，不会自动保存相册。",
        );
        if (verified.current !== `${v.store_id}:${v.projection_id}`) {
          verified.current = `${v.store_id}:${v.projection_id}`;
          args.onReady();
        }
      } else if (v.mode !== "NO_ACTIVE_SOURCE" && args.recovery?.result) {
        setNotice("来源上下文已变化，原任务不代表当前索引；查询草稿未改变。");
      }
    } catch (e) {
      if (alive.current && ticket === epoch.current) {
        setValue(null);
        setNotice(
          args.recovery?.result ? "已提交，状态读取失败；不会重复提交。" : "",
        );
        if (
          e instanceof APIError &&
          [404, 405].includes(e.status) &&
          !bid &&
          !args.recovery?.result?.build_id &&
          !args.recovery?.observed?.build_id
        )
          setUnsupported(true);
        else fail(e);
      }
    } finally {
      if (ticket === epoch.current) {
        flight.current = false;
        setReading(false);
      }
    }
  }
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      epoch.current++;
      flight.current = false;
    };
  }, []);
  useEffect(() => {
    epoch.current++;
    flight.current = false;
    setReading(false);
    setValue(null);
    setUnsupported(enabled && !supported);
    if (active && enabled && supported) void refresh();
  }, [
    active,
    enabled,
    dataKey,
    session,
    recovery?.result?.build_id,
    recovery?.observed?.build_id,
  ]);
  useEffect(() => {
    if (!active || !enabled || !supported) return;
    const timer = window.setInterval(() => {
      if (!writeFlight.current) void refresh();
    }, 1000);
    const focus = () => {
      setRecovery(stored());
      void refresh();
    };
    window.addEventListener("focus", focus);
    return () => {
      clearInterval(timer);
      window.removeEventListener("focus", focus);
    };
  }, [active, enabled, supported]);
  async function send(body: Body) {
    if (
      writeFlight.current ||
      foreign ||
      !latest.current.active ||
      !latest.current.enabled ||
      !latest.current.supported
    )
      return;
    writeFlight.current = true;
    epoch.current++;
    flight.current = false;
    setReading(false);
    setBusy(true);
    setError("");
    const r: Recovery = {
      store_id: body.expected_context.store_id,
      body,
      route,
    };
    try {
      if ((await hash(body.expected_context)) !== body.context_checksum) {
        save({ ...r, body: null });
        throw new APIError(
          "INIT_CONTEXT_INVALID",
          "恢复上下文校验失败；仅允许查证",
          409,
        );
      }
      const digest = await hash(body);
      r.request_hash = digest;
      save(r);
      const result = await mutate<Result>(
        PATH,
        body,
        (v) => validate(v, r.store_id, digest, body),
        (intent) => {
          r.idempotency_key = intent.idempotency_key;
          save(r);
        },
      );
      save({ ...r, result });
      setNotice("初始化已提交，正在读取真实任务状态；相册尚未保存。");
      await refresh(result.build_id);
    } catch (e) {
      if (
        definitivelyRejected(e) &&
        stored()?.idempotency_key === r.idempotency_key
      ) {
        sessionStorage.removeItem(BOX);
        setRecovery(null);
      } else if (!sessionStorage.getItem("pvi.pending") && !r.idempotency_key) {
        sessionStorage.removeItem(BOX);
        setRecovery(null);
      }
      fail(e);
    } finally {
      writeFlight.current = false;
      setBusy(false);
    }
  }
  async function resolve() {
    if (writeFlight.current || !value) return;
    const currentPending = pending();
    const savedControl = recovery?.control;
    const original = savedControl?.idempotency_key
      ? {
          method: "POST",
          path: savedControl.path,
          idempotency_key: savedControl.idempotency_key,
          request_hash: savedControl.request_hash,
        }
      : recovery?.idempotency_key && !recovery.result
        ? {
            method: "POST",
            path: PATH,
            idempotency_key: recovery.idempotency_key,
            request_hash: recovery.request_hash!,
          }
        : currentPending;
    if (
      !original ||
      (original.path !== PATH && original.path !== recovery?.control?.path) ||
      original.method !== "POST"
    )
      return;
    writeFlight.current = true;
    epoch.current++;
    flight.current = false;
    setReading(false);
    setBusy(true);
    setError("");
    try {
      const found = await request<{ state: string; result?: Result }>(
        "/api/operations/resolve",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            method: "POST",
            path: original.path,
            idempotency_key: original.idempotency_key,
          }),
        },
      );
      if (found.state === "FOUND" && found.result) {
        if (original.path !== PATH) {
          const control = found.result as unknown as {
            job_id: string;
            kind: string;
          };
          if (
            original.request_hash !== (await hash({})) ||
            control.job_id !== recovery?.control?.job_id ||
            control.kind !== "workflows.tags.source_set_build"
          )
            throw new APIError("INIT_RECEIPT_MISMATCH", "取消回执不匹配", 409);
          if (
            pending() &&
            pending()?.idempotency_key === original.idempotency_key &&
            (pending()?.path !== original.path ||
              pending()?.request_hash !== original.request_hash)
          )
            throw new APIError("INIT_PENDING_CHANGED", "待确认请求已变化", 409);
          if (
            pending()?.idempotency_key === original.idempotency_key &&
            pending()?.path === original.path
          )
            sessionStorage.removeItem("pvi.pending");
          save({ ...recovery!, control: undefined });
          setNotice("取消操作已查证，请核对真实终态。");
          await refresh();
          return;
        }
        validate(
          found.result,
          value.store_id,
          original.request_hash,
          ownsPending ? recovery?.body : null,
        );
        if (
          pending() &&
          pending()?.idempotency_key === original.idempotency_key &&
          (pending()?.path !== original.path ||
            pending()?.request_hash !== original.request_hash)
        )
          throw new APIError("INIT_PENDING_CHANGED", "待确认请求已变化", 409);
        if (
          pending()?.idempotency_key === original.idempotency_key &&
          pending()?.path === original.path
        )
          sessionStorage.removeItem("pvi.pending");
        save({
          store_id: value.store_id,
          body: ownsPending ? recovery?.body || null : null,
          result: found.result,
          idempotency_key: original.idempotency_key,
          request_hash: original.request_hash,
          route,
        });
        setNotice("初始化已查证提交，正在核对当前投影。");
        await refresh(found.result.build_id);
      } else
        setNotice("尚未查到回执；未证明未提交。仅可用保留的原始请求同键重试。");
    } catch (e) {
      fail(e);
    } finally {
      writeFlight.current = false;
      setBusy(false);
    }
  }
  async function cancel(retry = false) {
    if (
      !value?.build ||
      writeFlight.current ||
      busy ||
      (!retry && (p || foreign))
    )
      return;
    writeFlight.current = true;
    epoch.current++;
    flight.current = false;
    setReading(false);
    setBusy(true);
    let cancelKey = "";
    try {
      const control =
        retry && recovery?.control
          ? recovery.control
          : {
              path: `/api/jobs/${value.build.job_id}/cancel`,
              job_id: value.build.job_id,
              request_hash: await hash({}),
            };
      if (control.job_id !== value.build.job_id)
        throw new APIError("INIT_BUILD_MISMATCH", "取消任务归属已变化", 409);
      const previous = recovery || {
        store_id: value.store_id,
        body: null,
        route,
      };
      save({ ...previous, control });
      await mutate<{ job_id: string; kind: string }>(
        control.path,
        {},
        (r) => {
          if (
            r.job_id !== control.job_id ||
            r.kind !== "workflows.tags.source_set_build"
          )
            throw new APIError("INIT_RECEIPT_MISMATCH", "取消回执不匹配", 409);
        },
        (intent) => {
          cancelKey = intent.idempotency_key;
          save({
            ...previous,
            control: { ...control, idempotency_key: intent.idempotency_key },
          });
        },
      );
      save({ ...previous, control: undefined });
      setNotice("取消已请求，等待任务实际终态；已发布的投影不会回滚。");
      await refresh();
    } catch (e) {
      if (definitivelyRejected(e)) {
        const r = stored();
        if (
          r?.control?.job_id === value.build.job_id &&
          r.control.idempotency_key === cancelKey
        )
          save({ ...r, control: undefined });
      }
      fail(e);
    } finally {
      writeFlight.current = false;
      setBusy(false);
    }
  }
  async function retryOriginal() {
    const r = latest.current.recovery;
    if (!r || busy) return;
    const original = r.control
      ? {
          method: "POST",
          path: r.control.path,
          idempotency_key: r.control.idempotency_key,
          request_hash: r.control.request_hash,
        }
      : {
          method: "POST",
          path: PATH,
          idempotency_key: r.idempotency_key,
          request_hash: r.request_hash,
        };
    if (
      !original.idempotency_key ||
      !original.request_hash ||
      (!r.control && !r.body)
    )
      return;
    const current = pending();
    if (
      sessionStorage.getItem("pvi.pending") &&
      (!current ||
        current.path !== original.path ||
        current.idempotency_key !== original.idempotency_key ||
        current.request_hash !== original.request_hash)
    ) {
      setError("另一操作结果待确认，请先回原入口恢复。");
      return;
    }
    if ((await hash(r.control ? {} : r.body!)) !== original.request_hash) {
      setError("原请求校验失败，仅允许查证。");
      return;
    }
    sessionStorage.setItem("pvi.pending", JSON.stringify(original));
    if (r.control) await cancel(true);
    else await send(r.body!);
  }
  return {
    value,
    error,
    notice,
    unsupported,
    enabled,
    reading,
    busy,
    foreign,
    ownsPending,
    lookupAvailable: hasInitializationLookup(p, recovery),
    locked:
      busy ||
      ownsPending ||
      Boolean(
        recovery?.control?.idempotency_key ||
        (!recovery?.result && recovery?.idempotency_key),
      ),
    canRetry:
      supported &&
      enabled &&
      !foreign &&
      Boolean(
        (recovery?.control?.idempotency_key && value?.build) ||
        (recovery?.idempotency_key && recovery?.body),
      ),
    recovery,
    refresh,
    resolve,
    cancel,
    prepare: () =>
      value?.available_actions.prepare_confirmed.allowed &&
      !p &&
      send({
        initialization_schema_version: 1,
        mode: "CONFIRMED_ONLY",
        expected_context: value.context,
        context_checksum: value.context_checksum,
      }),
    retryOriginal,
  };
}
