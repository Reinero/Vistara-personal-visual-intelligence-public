import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  APIError,
  canonical,
  importLibraryFromURL,
  mutate,
  resolvePending,
  sessionFromURL,
} from "./api";

describe("launcher import handoff", () => {
  const library = "12345678-1234-1234-1234-123456789abc";
  afterEach(() => vi.unstubAllGlobals());
  it("strips secrets and unrelated query text while retaining only a valid library on the new import route", () => {
    const replaceState = vi.fn();
    vi.stubGlobal("window", {
      location: {
        pathname: "/imports",
        search: "?library_id=" + library + "&path=D%3A%5Cprivate&token=wrong",
        hash: "#token=session-secret",
      },
    });
    vi.stubGlobal("history", { replaceState });
    expect(sessionFromURL()).toBe("session-secret");
    expect(replaceState).toHaveBeenCalledWith(
      null,
      "",
      "/imports?library_id=" + library,
    );
  });
  it.each([
    ["/imports", "?library_id=not-a-library"],
    ["/imports", "?library_id=" + library + "&library_id=" + library],
    ["/imports/history", "?library_id=" + library],
    ["/imports/prepare/old", "?library_id=" + library],
    ["/browse", "?library_id=" + library],
  ])("does not interpret %s %s as a new-import handoff", (pathname, search) => {
    expect(importLibraryFromURL(pathname, search)).toBeNull();
    const replaceState = vi.fn();
    vi.stubGlobal("window", {
      location: { pathname, search, hash: "#token=session-secret" },
    });
    vi.stubGlobal("history", { replaceState });
    expect(sessionFromURL()).toBe("session-secret");
    expect(replaceState).toHaveBeenCalledWith(null, "", pathname);
  });
});
describe("request identity", () => {
  it("sorts nested keys without rewriting Chinese strings or arrays", () => {
    expect(canonical({ z: [3, 1], a: { y: "蓝 色", b: true } })).toBe(
      '{"a":{"b":true,"y":"蓝 色"},"z":[3,1]}',
    );
  });
});

describe("mutation receipt verification", () => {
  beforeEach(() => {
    const values = new Map<string, string>();
    vi.stubGlobal("sessionStorage", {
      getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => values.set(key, value),
      removeItem: (key: string) => values.delete(key),
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(JSON.stringify({ owner: "wrong" }), { status: 200 }),
      ),
    );
  });
  afterEach(() => vi.unstubAllGlobals());
  it("preserves a key after an asynchronous owner validator rejects a 200 response", async () => {
    await expect(
      mutate("/one", { id: 1 }, async () => {
        await Promise.resolve();
        throw new APIError("WRONG_OWNER", "wrong owner", 409);
      }),
    ).rejects.toMatchObject({ code: "WRONG_OWNER" });
    const saved = JSON.parse(sessionStorage.getItem("pvi.pending")!);
    expect(saved.path).toBe("/one");
    await mutate("/one", { id: 1 }, () => {});
    expect(sessionStorage.getItem("pvi.pending")).toBeNull();
    expect(vi.mocked(fetch).mock.calls[1][1]?.headers).toMatchObject({
      "Idempotency-Key": saved.idempotency_key,
    });
  });
  it("still clears a definitively rejected HTTP request", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(JSON.stringify({ error: { code: "CONFLICT" } }), {
            status: 409,
          }),
      ),
    );
    const validate = vi.fn();
    await expect(mutate("/one", {}, validate)).rejects.toMatchObject({
      code: "CONFLICT",
    });
    expect(validate).not.toHaveBeenCalled();
    expect(sessionStorage.getItem("pvi.pending")).toBeNull();
  });

  it("keeps an alias replay key across auth errors and only resolves with its owner", async () => {
    const path = "/api/tags/user-aliases";
    const data = { alias: "赤瞳" };
    await expect(
      mutate(path, data, () => {
        throw new APIError("WRONG_RECEIPT", "wrong");
      }),
    ).rejects.toThrow();
    const saved = sessionStorage.getItem("pvi.pending")!;
    const key = JSON.parse(saved).idempotency_key;
    const mocked = vi.fn(
      async () =>
        new Response(JSON.stringify({ error: { code: "SESSION_REQUIRED" } }), {
          status: 401,
        }),
    );
    vi.stubGlobal("fetch", mocked);
    await expect(
      mutate(path, data, undefined, undefined, {
        key,
        confirmedRejection: () => false,
      }),
    ).rejects.toMatchObject({ status: 401 });
    expect(sessionStorage.getItem("pvi.pending")).toBe(saved);
    await expect(resolvePending()).rejects.toMatchObject({
      code: "ALIAS_RECOVERY_REQUIRED",
    });
    await expect(resolvePending(() => {}, "different")).rejects.toMatchObject({
      code: "PENDING_OPERATION_CHANGED",
    });
    expect(mocked).toHaveBeenCalledTimes(1);
    mocked.mockImplementation(
      async () =>
        new Response(
          JSON.stringify({ state: "FOUND", result: { alias: "赤瞳" } }),
        ),
    );
    const validate = vi.fn();
    await resolvePending(validate, key);
    expect(validate).toHaveBeenCalledWith({ alias: "赤瞳" });
    expect(sessionStorage.getItem("pvi.pending")).toBeNull();
    await expect(
      mutate(path, data, undefined, undefined, {
        key,
        confirmedRejection: () => false,
      }),
    ).rejects.toMatchObject({ code: "UNCONFIRMED_OPERATION" });
    expect(mocked).toHaveBeenCalledTimes(2);
  });
});

class MemoryStorage implements Storage {
  private data = new Map<string, string>();
  get length() {
    return this.data.size;
  }
  clear() {
    this.data.clear();
  }
  key(i: number) {
    return [...this.data.keys()][i] ?? null;
  }
  getItem(k: string) {
    return this.data.get(k) ?? null;
  }
  setItem(k: string, v: string) {
    this.data.set(k, v);
  }
  removeItem(k: string) {
    this.data.delete(k);
  }
}
afterEach(() => vi.unstubAllGlobals());
it("a delayed success cannot erase a newer pending operation", async () => {
  const storage = new MemoryStorage();
  vi.stubGlobal("sessionStorage", storage);
  let finish!: (r: Response) => void;
  vi.stubGlobal(
    "fetch",
    () =>
      new Promise<Response>((r) => {
        finish = r;
      }),
  );
  const started = new Promise<void>((resolve) => {
    void Promise.resolve().then(() => resolve());
  });
  let intent: { idempotency_key: string } | null = null;
  const operation = mutate("/api/first", {}, undefined, (v) => {
    intent = v;
  });
  await started;
  await vi.waitFor(() => expect(intent).not.toBeNull());
  const next = {
    method: "POST",
    path: "/api/second",
    idempotency_key: "new-key",
    request_hash: "different",
  };
  storage.setItem("pvi.pending", JSON.stringify(next));
  finish(
    new Response(JSON.stringify({ ok: true }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }),
  );
  await expect(operation).rejects.toMatchObject({
    code: "PENDING_OPERATION_CHANGED",
  });
  expect(JSON.parse(storage.getItem("pvi.pending")!)).toEqual(next);
});
it("a delayed rejected request cannot clear a newer pending intent", async () => {
  const storage = new MemoryStorage();
  vi.stubGlobal("sessionStorage", storage);
  let finish!: (r: Response) => void;
  vi.stubGlobal(
    "fetch",
    () =>
      new Promise<Response>((r) => {
        finish = r;
      }),
  );
  let ready = false;
  const operation = mutate("/api/old", {}, undefined, () => {
    ready = true;
  });
  await vi.waitFor(() => expect(ready).toBe(true));
  const newer = JSON.stringify({
    method: "POST",
    path: "/api/new",
    idempotency_key: "next",
    request_hash: "next-hash",
  });
  storage.setItem("pvi.pending", newer);
  finish(
    new Response(
      JSON.stringify({ error: { code: "CONFLICT", message: "old" } }),
      { status: 409, headers: { "Content-Type": "application/json" } },
    ),
  );
  await expect(operation).rejects.toMatchObject({ code: "CONFLICT" });
  expect(storage.getItem("pvi.pending")).toBe(newer);
});
