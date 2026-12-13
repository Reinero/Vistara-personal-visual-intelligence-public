import { expect, test } from "vitest";
import { items, cases } from "../src/data";
import { initial, assign, search } from "../src/model";
test("intersection and query", () => {
  expect(search(items, ["白发"], "")).toHaveLength(4);
  expect(search(items, ["白发", "奇幻"], "").map((i) => i.id)).toEqual([
    "starlight",
    "silver-echo",
  ]);
  expect(search(items, ["白发"], "SILVER")).toHaveLength(1);
  expect(search(items, ["白发", "风景"], "")).toHaveLength(0);
});
test("immutable groups; invalid and duplicate actions ignored", () => {
  const f = initial(items),
    n = assign(f);
  expect(f.groups["silver-echo"]).toBe("");
  expect(n.groups["silver-echo"]).toBe("A");
  expect(assign({ ...n, candidate: f.candidate }).groups).toBe(n.groups);
  expect(assign({ ...f, target: "" }).groups).toBe(f.groups);
  expect(assign(n).candidate).toBe("");
});
test("GPU data", () => {
  const [r, t] = cases[0].metrics;
  expect(r.after / r.before).toBeCloseTo(1.69);
  expect(Math.round(100 * (1 - t.after / t.before))).toBe(22);
  expect([15.07, 17.15, 15.27].sort()[1]).toBe(t.before);
  expect([12.29, 11.5, 11.88].sort()[1]).toBe(t.after);
});
