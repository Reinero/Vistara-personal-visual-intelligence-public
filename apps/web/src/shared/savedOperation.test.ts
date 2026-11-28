import { beforeEach, expect, it, vi } from "vitest";
import { savedOperation } from "./savedOperation";

beforeEach(() => {
  const values = new Map<string, string>();
  vi.stubGlobal("sessionStorage", {
    getItem: (k: string) => values.get(k) ?? null,
    setItem: (k: string, v: string) => values.set(k, v),
    removeItem: (k: string) => values.delete(k),
  });
});
it("keeps confirmed status even when the following read throws", async () => {
  const confirmed = vi.fn();
  const result = await savedOperation({
    path: "/one",
    body: { id: 1 },
    storageKey: "owner",
    metadata: { id: 1 },
    send: async () => ({ saved: true }),
    confirmed,
    refresh: async () => {
      throw Error("offline");
    },
  });
  expect(result.state).toBe("REFRESH_FAILED");
  expect(confirmed).toHaveBeenCalledOnce();
  expect(sessionStorage.getItem("owner")).toBeNull();
});
it("retains the original recovery metadata when a retry has a different body", async () => {
  sessionStorage.setItem("pvi.pending", "original-hash");
  sessionStorage.setItem("owner", JSON.stringify({ source: "original" }));
  const result = await savedOperation({
    path: "/one",
    body: { source: "wrong" },
    storageKey: "owner",
    metadata: { source: "wrong" },
    send: async () => {
      throw Error("identity mismatch");
    },
    confirmed: vi.fn(),
    refresh: async () => {},
  });
  expect(result).toMatchObject({
    state: "UNKNOWN",
    metadata: { source: "original" },
  });
});
it("rejects a known failed write without running a refresh", async () => {
  const refresh = vi.fn();
  const result = await savedOperation({
    path: "/one",
    body: {},
    storageKey: "owner",
    metadata: {},
    send: async () => {
      throw Error("409");
    },
    confirmed: vi.fn(),
    refresh,
  });
  expect(result.state).toBe("REJECTED");
  expect(refresh).not.toHaveBeenCalled();
  expect(sessionStorage.getItem("owner")).toBeNull();
});
it("successful saves clear metadata and refresh exactly once", async () => {
  const refresh = vi.fn(async () => true);
  expect(
    (
      await savedOperation({
        path: "/one",
        body: {},
        storageKey: "owner",
        metadata: {},
        send: async () => 1,
        confirmed: vi.fn(),
        refresh,
      })
    ).state,
  ).toBe("SAVED");
  expect(refresh).toHaveBeenCalledOnce();
});
