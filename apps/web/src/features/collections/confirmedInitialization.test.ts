import { APIError } from "../../shared/api";
import { describe, it, expect } from "vitest";
import {
  parseInitRecovery,
  definitivelyRejected,
  hasInitializationLookup,
  validateInitReadiness,
} from "./confirmedInitializationRecovery";
const ctx = {
  store_id: "s",
  catalog_revision: 0,
  taxonomy_revision: 0,
  source_registry_revision: 0,
  activation_revision: 0,
  active_source_set_id: null,
  legacy_profile_id: null,
  expected_projection_id: null,
  capability_revision: 0,
};
const body = {
  initialization_schema_version: 1,
  mode: "CONFIRMED_ONLY",
  expected_context: ctx,
  context_checksum: "a".repeat(64),
};
const recovery = {
  store_id: "s",
  route: "albums",
  body,
  request_hash: "b".repeat(64),
};
describe("Q1 persisted recovery boundaries", () => {
  it("damaged result cannot poison the known-body lookup with a forged build id", () => {
    const parsed = parseInitRecovery(
      JSON.stringify({ ...recovery, result: { build_id: 5 } }),
    );
    expect(parsed?.result).toBeUndefined();
    expect(parsed?.body).toEqual(body);
  });
  it("unknown user text in a guard is not retained for re-submission", () => {
    const parsed = parseInitRecovery(
      JSON.stringify({ ...recovery, body: { ...body, name: "private-draft" } }),
    );
    expect(parsed?.body).toBeNull();
  });
  it("cancel recovery cannot substitute another API path", () => {
    expect(
      parseInitRecovery(
        JSON.stringify({
          ...recovery,
          control: {
            path: "/api/libraries",
            job_id: "x",
            request_hash: "b".repeat(64),
          },
        }),
      ),
    ).toBeNull();
  });
  it("valid known receipt keeps its exact store and guard binding", () => {
    const result = {
      initialization_schema_version: 1,
      store_id: "s",
      mode: "CONFIRMED_ONLY",
      request_hash: "b".repeat(64),
      context_checksum: "a".repeat(64),
      outcome: "QUEUED",
      build_id: "b",
      job_id: "j",
      target_source_set_id: null,
      projection_id: null,
    };
    expect(
      parseInitRecovery(JSON.stringify({ ...recovery, result }))?.result,
    ).toEqual(result);
  });
});

// The payload is intentionally partial/untrusted: it must be rejected before a
// success callback or task state is adopted.
it("known build cannot disappear behind current=true", () => {
  const value = {
    initialization_schema_version: 1,
    store_id: "s",
    context: { store_id: "s" },
    current: true,
    projection_format: 3,
    projection_id: "p",
    available_actions: { prepare_confirmed: { allowed: false } },
    build: null,
  };
  expect(() =>
    validateInitReadiness(
      value as Parameters<typeof validateInitReadiness>[0],
      "b",
    ),
  ).toThrow(/构建回执/);
});

it("client receipt errors are not proof of an HTTP rejection", () => {
  const local = new APIError("INIT_RECEIPT_MISMATCH", "local", 409);
  expect(definitivelyRejected(local)).toBe(false);
  const remote = new APIError("INIT_CONTEXT_CHANGED", "server", 409);
  remote.httpResponse = true;
  expect(definitivelyRejected(remote)).toBe(true);
  const unknown = new APIError("UNKNOWN", "server", 503);
  unknown.httpResponse = true;
  expect(definitivelyRejected(unknown)).toBe(false);
});

it("an idle completed index exposes no no-op lookup button", () => {
  expect(hasInitializationLookup(null, null)).toBe(false);
  expect(
    hasInitializationLookup({ path: "/api/jobs/foreign/cancel" }, null),
  ).toBe(false);
  expect(
    hasInitializationLookup({ path: "/api/tags/projections/rebuild" }, null),
  ).toBe(true);
});
