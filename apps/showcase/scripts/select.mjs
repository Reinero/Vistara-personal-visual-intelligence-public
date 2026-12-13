import process from "node:process";
import { readFileSync } from "node:fs";
import { createHash } from "node:crypto";
export function select(input, internal, read) {
  const allowed = (x) =>
    internal ||
    (x.status === "approved_public" &&
      x.reviewed_by &&
      x.review_date &&
      x.redistribution_approved === true);
  const items = input.items.filter(allowed),
    cases = input.cases.filter(allowed);
  if (
    cases.some(
      (c) =>
        ![
          "public_source_pending_review",
          "candidate_internal",
          "approved_public",
        ].includes(c.status),
    )
  )
    throw Error("Unknown status");
  if (
    !internal &&
    (items.length !== input.items.length ||
      cases.length !== input.cases.length ||
      cases.length !== 4 ||
      cases[0].source !== "People-GPU-Benchmark.md" ||
      items.length !== 12)
  )
    throw Error("Unexpected or unapproved records");
  const seen = new Set(),
    files = [];
  for (const i of items) {
    if (
      !/^[a-z0-9-]+$/.test(i.id) ||
      seen.has(i.id) ||
      i.asset !== "media/" + i.id + ".jpg" ||
      !["", "A", "B", "C"].includes(i.group) ||
      (i.group && !i.tags.includes("人物")) ||
      i.source !== "synthetic_fixture" ||
      !i.tags.length ||
      i.contains_personal_data !== false ||
      !i.license
    )
      throw Error("Invalid asset " + i.id);
    seen.add(i.id);
    const source = read(i.asset);
    if (createHash("sha256").update(source).digest("hex") !== i.sha256)
      throw Error("Hash mismatch");
    files.push({ type: "asset", fileName: i.asset, source });
  }
  if (
    !items.some(
      (i) =>
        !i.group && ["人物", "白发", "奇幻"].every((t) => i.tags.includes(t)),
    ) ||
    !cases.some((c) => c.id === "people-gpu")
  )
    throw Error("Missing approved gallery or GPU evidence");
  if (
    new Set(cases.map((c) => c.id)).size !== cases.length ||
    cases.some(
      (c) =>
        !c.source ||
        (c.id === "people-gpu"
          ? c.metrics.length !== 2
          : !internal &&
            (c.metrics.length !== 0 ||
              !/^pvi_core\/[a-z_/]+\.py$/.test(c.source))) ||
        !c.limits,
    )
  )
    throw Error("Invalid case");
  return {
    files,
    content: {
      items: items.map(({ id, title, zh, tags, group, asset, source }) => ({
        id,
        title,
        zh,
        tags,
        group,
        asset,
        source,
      })),
      cases: cases.map(
        ({
          id,
          title,
          source,
          status,
          problem,
          decision,
          conditions,
          checks,
          limits,
          metrics,
        }) => ({
          id,
          title,
          source,
          status,
          problem,
          decision,
          conditions,
          checks,
          limits,
          metrics: metrics.map(({ label, unit, before, after, note }) => ({
            label,
            unit,
            before,
            after,
            note,
          })),
        }),
      ),
    },
  };
}
export function load(internal) {
  const json = (p) => JSON.parse(readFileSync(p, "utf8"));
  const base = internal
    ? (process.env.SHOWCASE_REVIEW_DIR || ".private-review") + "/"
    : "approved/";
  return select(
    internal
      ? { items: json(base + "assets.json"), cases: json(base + "cases.json") }
      : json("approved.json"),
    internal,
    (p) => readFileSync(base + p),
  );
}
