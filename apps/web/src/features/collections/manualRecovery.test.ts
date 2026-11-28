import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  MANUAL_BOX,
  hash,
  pendingManual,
  restoreManual,
  verifyManual,
  type Recovery,
} from "./manualRecovery";
import type { Album, MemberBatch, Selection } from "./manualTypes";
beforeEach(() => {
  const values = new Map<string, string>();
  vi.stubGlobal("sessionStorage", {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, value),
    removeItem: (key: string) => values.delete(key),
  });
});
afterEach(() => vi.unstubAllGlobals());
it("unchanged rename accepts only its original version and request hash", () => {
  const r: Recovery = {
    kind: "ALBUM",
    path: "/api/manual-albums/a/rename",
    albumId: "a",
    storeId: "store",
    requestHash: "hash",
    body: { expected_revision: 3 },
  };
  const value = {
    kind: "MANUAL",
    album_id: "a",
    store_id: "store",
    revision: 3,
    operation_receipt: {
      request_hash: "hash",
      changed: false,
      original_expected_revision: 3,
      event_id: null,
    },
  } as Album;
  expect(() => verifyManual(value, r)).not.toThrow();
  expect(() => verifyManual({ ...value, revision: 4 }, r)).toThrow(
    "原手动相册",
  );
  expect(() =>
    verifyManual(
      {
        ...value,
        operation_receipt: {
          ...value.operation_receipt!,
          request_hash: "other",
        },
      },
      r,
    ),
  ).toThrow("原手动相册");
});
it("later member-batch control receipt cannot impersonate this request", () => {
  const r: Recovery = {
    kind: "CONTROL",
    path: "/api/manual-member-batches/b/retry",
    batchId: "b",
    albumId: "a",
    storeId: "store",
    requestHash: "hash",
    body: { expected_revision: 2, expected_attempt_id: "old" },
  };
  const value = {
    batch_id: "b",
    album_id: "a",
    store_id: "store",
    revision: 3,
    latest_attempt_id: "new",
    state: "QUEUED",
    job_state: "QUEUED",
    cancel_requested: false,
    operation_receipt: {
      request_hash: "hash",
      changed: true,
      original_expected_revision: 2,
      event_id: null,
    },
  } as MemberBatch;
  expect(() => verifyManual(value, r)).not.toThrow();
  expect(() => verifyManual({ ...value, revision: 4 }, r)).toThrow(
    "原手动相册",
  );
  expect(() => verifyManual({ ...value, latest_attempt_id: "old" }, r)).toThrow(
    "原手动相册",
  );
});
it("v2 selection receipt binds album purpose and original membership revision", () => {
  const r: Recovery = {
    kind: "SELECTION",
    path: "/api/manual-albums/a/member-selection",
    albumId: "a",
    storeId: "store",
    requestHash: "hash",
    body: { expected_revision: 7 },
  };
  const value = {
    selection_id: "s",
    revision: 1,
    purpose: "MEMBER_REMOVE",
    album_id: "a",
    album_revision: 7,
    context: { store_id: "store", catalog: 1 },
    operation_receipt: {
      request_hash: "hash",
      changed: true,
      event_id: null,
      original_expected_revision: 7,
    },
  } as Selection;
  expect(() => verifyManual(value, r)).not.toThrow();
  expect(() => verifyManual({ ...value, album_id: "other" }, r)).toThrow(
    "原手动相册",
  );
  expect(() => verifyManual({ ...value, album_revision: 8 }, r)).toThrow(
    "原手动相册",
  );
});
it("scoped selection cancellation stays manual-owned with damaged recovery metadata", () => {
  const path = "/api/manual-albums/a/member-selections/s/cancel";
  sessionStorage.setItem(
    "pvi.pending",
    JSON.stringify({
      method: "POST",
      path,
      request_hash: "hash",
      idempotency_key: "key",
    }),
  );
  sessionStorage.setItem(MANUAL_BOX, "{broken");
  expect(pendingManual()).toBe(true);
  expect(restoreManual()).toEqual({ kind: "LOOKUP", path });
  expect(sessionStorage.getItem("pvi.pending")).toContain("key");
});
it("raw names hash before server trim and without Unicode normalization", async () => {
  expect(await hash({ name: "  原 名称  " })).not.toBe(
    await hash({ name: "原 名称" }),
  );
  expect(await hash({ name: "e\u0301" })).not.toBe(await hash({ name: "é" }));
});

it("incomplete rename recovery degrades to lookup instead of trapping a valid receipt", () => {
  const path = "/api/manual-albums/a/rename";
  sessionStorage.setItem(
    "pvi.pending",
    JSON.stringify({
      method: "POST",
      path,
      request_hash: "hash",
      idempotency_key: "key",
    }),
  );
  sessionStorage.setItem(
    MANUAL_BOX,
    JSON.stringify({
      path,
      kind: "ALBUM",
      albumId: "a",
      storeId: "store",
      requestHash: "hash",
      needsName: true,
      body: {},
    }),
  );
  expect(restoreManual()).toEqual({ path, kind: "LOOKUP" });
});

it("lookup-only archive recovery rejects another selection receipt from the same album", () => {
  const recovery: Recovery = {
    kind: "LOOKUP",
    path: "/api/manual-albums/a/archive",
    requestHash: "same-body-hash",
  };
  const wrong = {
    selection_id: "other-selection",
    selection_schema_version: 2,
    album_id: "a",
    purpose: "MEMBER_REMOVE",
    revision: 3,
    state: "ARCHIVED",
    operation_receipt: {
      request_hash: "same-body-hash",
      changed: true,
      event_id: null,
      original_expected_revision: 2,
    },
  } as Selection;
  expect(() => verifyManual(wrong, recovery)).toThrow("原手动相册");
});

it("lookup-only scoped cancellation binds the selection ID as well as its album", () => {
  const recovery: Recovery = {
    kind: "LOOKUP",
    path: "/api/manual-albums/a/member-selections/original/cancel",
    requestHash: "same-body-hash",
  };
  const wrong = {
    selection_id: "other-selection",
    selection_schema_version: 2,
    album_id: "a",
    purpose: "MEMBER_REMOVE",
    revision: 3,
    cancel_requested: true,
    operation_receipt: {
      request_hash: "same-body-hash",
      changed: true,
      event_id: null,
      original_expected_revision: 2,
    },
  } as Selection;
  expect(() => verifyManual(wrong, recovery)).toThrow("原手动相册");
});

it.each(["ALBUM", "LOOKUP"] as const)(
  "%s archive and restore receipts must match the requested state transition",
  (kind) => {
    for (const [action, state, wrongState] of [
      ["archive", "ARCHIVED", "ACTIVE"],
      ["restore", "ACTIVE", "ARCHIVED"],
    ]) {
      const recovery: Recovery = {
        kind,
        path: `/api/manual-albums/a/${action}`,
        albumId: "a",
        storeId: "store",
        requestHash: "same-body",
        body: { expected_revision: 2 },
      };
      const value = {
        kind: "MANUAL",
        album_id: "a",
        store_id: "store",
        revision: 3,
        state,
        operation_receipt: {
          request_hash: "same-body",
          changed: true,
          original_expected_revision: 2,
          event_id: "event",
        },
      } as Album;
      expect(() => verifyManual(value, recovery)).not.toThrow();
      expect(() =>
        verifyManual({ ...value, state: wrongState } as Album, recovery),
      ).toThrow("原手动相册");
    }
  },
);

it.each(["SELECTION_CANCEL", "LOOKUP"] as const)(
  "%s selection cancellation requires an affirmative cancellation flag",
  (kind) => {
    for (const scoped of [false, true]) {
      const recovery: Recovery = {
        kind,
        path: scoped
          ? "/api/manual-albums/a/member-selections/s/cancel"
          : "/api/asset-selections/s/cancel",
        albumId: "a",
        selectionId: "s",
        storeId: "store",
        requestHash: "same-body",
        body: { expected_revision: 2 },
      };
      const value = {
        selection_id: "s",
        selection_schema_version: scoped ? 2 : 1,
        album_id: "a",
        purpose: "MEMBER_REMOVE",
        revision: 3,
        cancel_requested: true,
        context: { store_id: "store", catalog: 1 },
        operation_receipt: {
          request_hash: "same-body",
          changed: true,
          original_expected_revision: 2,
          event_id: null,
        },
      } as Selection;
      expect(() => verifyManual(value, recovery)).not.toThrow();
      expect(() =>
        verifyManual({ ...value, cancel_requested: false }, recovery),
      ).toThrow("原手动相册");
    }
  },
);

it.each(["CONTROL", "LOOKUP"] as const)(
  "%s member-batch cancel and retry acknowledge their original action state",
  (kind) => {
    for (const action of ["cancel", "retry"]) {
      const recovery: Recovery = {
        kind,
        path: `/api/manual-member-batches/b/${action}`,
        batchId: "b",
        albumId: "a",
        storeId: "store",
        requestHash: "same-body",
        body: { expected_revision: 2, expected_attempt_id: "old" },
      };
      const value = {
        batch_id: "b",
        album_id: "a",
        operation: "ADD",
        store_id: "store",
        revision: 3,
        latest_attempt_id: action === "cancel" ? "old" : "new",
        state: action === "cancel" ? "CANCELLED" : "QUEUED",
        job_state: action === "cancel" ? "CANCELLED" : "QUEUED",
        cancel_requested: action === "cancel",
        operation_receipt: {
          request_hash: "same-body",
          changed: true,
          original_expected_revision: 2,
          event_id: null,
        },
      } as MemberBatch;
      expect(() => verifyManual(value, recovery)).not.toThrow();
      expect(() =>
        verifyManual(
          { ...value, cancel_requested: !value.cancel_requested },
          recovery,
        ),
      ).toThrow("原手动相册");
      if (action === "retry")
        expect(() =>
          verifyManual(
            { ...value, state: "SUCCEEDED", job_state: "SUCCEEDED" },
            recovery,
          ),
        ).toThrow("原手动相册");
    }
  },
);
