import { useEffect, useRef, useState } from "react";
import { APIError, mutate, resolvePending } from "../../shared/api";
import { savedOperation } from "../../shared/savedOperation";
import {
  MANUAL_BOX,
  hash,
  pendingManual,
  restoreManual,
  verifyManual,
  type Recovery,
  type Result,
  type SafeBody,
} from "./manualRecovery";

export function useManualWrites({
  invalidate,
  acknowledged,
  refresh,
  onError,
}: {
  invalidate: () => void;
  acknowledged: (value: Result, recovery: Recovery) => void;
  refresh: (value: Result, recovery: Recovery) => Promise<boolean | void>;
  onError: (e: unknown) => void;
}) {
  const [pending, setPending] = useState<Recovery | null>(restoreManual),
    [busy, setBusy] = useState(false);
  const [message, setMessage] = useState(""),
    [error, setError] = useState("");
  const lock = useRef(false),
    alive = useRef(true),
    original = useRef<SafeBody | null>(null);
  const latest = useRef({ pending });
  latest.current = { pending };
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);
  function fail(e: unknown) {
    if (e instanceof APIError && e.code === "STALE_SESSION") return;
    setError(`${(e as APIError).code || "ERROR"} · ${(e as Error).message}`);
    if (e instanceof APIError && [401, 403].includes(e.status)) onError(e);
  }
  function confirm(value: Result, recovery: Recovery) {
    setPending(null);
    latest.current.pending = null;
    original.current = null;
    setMessage("请求已保存；成员变化请以最新批次结果为准。");
    acknowledged(value, recovery);
  }
  async function write(
    path: string,
    body: SafeBody,
    metadata: Omit<Recovery, "requestHash"> & { requestHash?: string },
  ) {
    if (lock.current) return;
    if (sessionStorage.getItem("pvi.pending") && !pendingManual()) {
      setError("请先恢复其他页面的待确认请求。");
      return;
    }
    lock.current = true;
    setBusy(true);
    setError("");
    invalidate();
    try {
      const recovery: Recovery = {
        ...metadata,
        path,
        requestHash: metadata.requestHash || (await hash(body)),
      };
      if (!pendingManual()) original.current = body;
      const result = await savedOperation<Result, Recovery>({
        path,
        body,
        storageKey: MANUAL_BOX,
        metadata: recovery,
        send: (target, payload) =>
          mutate<Result>(target, payload, (value) =>
            verifyManual(value, recovery),
          ),
        confirmed: (value) => confirm(value, recovery),
        refresh: (value) => refresh(value, recovery),
      });
      if (!alive.current) return;
      if (result.state === "UNKNOWN") {
        setPending(result.metadata);
        setMessage("结果待确认。保留原 key 查证或重试，不重新创建操作。");
      }
      if (result.state === "REJECTED") {
        setPending(null);
        setMessage("请求未接受，草稿保留。请刷新实体版本后重新核对。");
      }
      if (result.state === "REFRESH_FAILED")
        setMessage("请求已保存，但当前读取失败。请刷新，不要当成未提交重做。");
      if (result.state !== "SAVED") fail(result.error);
    } catch (e) {
      if (alive.current) fail(e);
    } finally {
      lock.current = false;
      if (alive.current) setBusy(false);
    }
  }
  async function resolve() {
    if (lock.current || !pending) return;
    const recovery = pending,
      saved = sessionStorage.getItem("pvi.pending");
    lock.current = true;
    setBusy(true);
    setError("");
    invalidate();
    let confirmed = false;
    try {
      const result = (await resolvePending()) as {
        state: string;
        result?: Result;
      };
      if (!alive.current) return;
      if (result.state === "FOUND") {
        const identity = {
          ...recovery,
          requestHash:
            recovery.requestHash ||
            (saved ? JSON.parse(saved).request_hash : undefined),
        };
        verifyManual(result.result!, identity);
        confirmed = true;
        sessionStorage.removeItem(MANUAL_BOX);
        confirm(result.result!, identity);
        if ((await refresh(result.result!, identity)) === false)
          setMessage(
            "请求已保存，但当前读取失败。请刷新，不要当成未提交重做。",
          );
      } else
        setMessage(
          "尚无回执不代表未提交。请重填精确原名称（如需），保持原 key 重试。",
        );
    } catch (e) {
      if (!confirmed && saved) sessionStorage.setItem("pvi.pending", saved);
      if (alive.current) fail(e);
    } finally {
      lock.current = false;
      if (alive.current) setBusy(false);
    }
  }
  function retry(name: string) {
    if (!pending || pending.kind === "LOOKUP" || !pending.body) return;
    const body = original.current || {
      ...pending.body,
      ...(pending.needsName ? { name } : {}),
    };
    void write(pending.path, body, pending);
  }
  const foreign =
    Boolean(sessionStorage.getItem("pvi.pending")) && !pendingManual();
  return {
    pending,
    busy,
    locked: busy || Boolean(pending) || foreign,
    foreign,
    message,
    error,
    fail,
    write,
    resolve,
    retry,
    canLeave: (dirty: boolean) =>
      !lock.current &&
      !latest.current.pending &&
      (!dirty ||
        window.confirm(
          "手动相册草稿尚未保存，离开会丢失名称或选择。是否离开？",
        )),
    protected: () => lock.current || Boolean(latest.current.pending),
    readRecovered: () =>
      setMessage((old) =>
        old.startsWith("请求已保存，但当前读取失败")
          ? "请求已保存，当前状态已刷新。"
          : old,
      ),
  };
}
