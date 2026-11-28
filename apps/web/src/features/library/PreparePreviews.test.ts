import { expect, it } from "vitest";
import { validateBackfillReceipt } from "./PreparePreviews";
it("backfill receipt must identify the original fixed selection before acknowledgement", () => {
  expect(
    validateBackfillReceipt({ selection_id: "s", job_id: "job-1" }, "s"),
  ).toBe("job-1");
  for (const value of [
    null,
    {},
    { selection_id: "other", job_id: "job-1" },
    { selection_id: "s", job_id: "" },
    { selection_id: "s", job_id: 42 },
    { selection_id: "s", job_id: "../jobs" },
  ])
    expect(() => validateBackfillReceipt(value, "s")).toThrow(/回执/);
});
