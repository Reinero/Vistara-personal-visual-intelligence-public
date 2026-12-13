import { load, select } from "./select.mjs";
import { readFileSync, readdirSync, lstatSync, writeFileSync } from "node:fs";
import { createHash } from "node:crypto";
import assert from "node:assert/strict";
const hash = (b) => createHash("sha256").update(b).digest("hex");
const registry = JSON.parse(readFileSync("approved.json"));
const { files } = load(false);
const read = (p) => readFileSync("approved/" + p);
const reject = (delta) =>
  assert.throws(() => select({ ...registry, ...delta }, false, read));
reject({ items: [] });
reject({ cases: [] });
reject({ cases: [...registry.cases, { status: "candidate_internal" }] });
for (const change of [
  { asset: "../secret.svg" },
  { status: "candidate_internal" },
  { redistribution_approved: false },
  { sha256: "0" },
  { contains_personal_data: true },
  { group: "D" },
  { source: "unknown" },
])
  reject({
    items: [{ ...registry.items[0], ...change }, ...registry.items.slice(1)],
  });
const dist = "dist-public/";
const walk = (prefix = "") =>
  readdirSync(dist + prefix).flatMap((x) => {
    const path = prefix + x,
      st = lstatSync(dist + path);
    assert(!st.isSymbolicLink());
    return st.isDirectory() ? walk(path + "/") : [path];
  });
const paths = walk().sort();
const html = readFileSync(dist + "index.html", "utf8");
const allowed = [
  "index.html",
  "NOTICE.txt",
  "ARTWORK.txt",
  ...files.map((f) => f.fileName),
];
for (const ext of ["js", "css"]) {
  const path = paths.find(
    (p) => p.startsWith("assets/index-") && p.endsWith("." + ext),
  );
  assert(
    path &&
      html.includes("/Vistara-personal-visual-intelligence-public/" + path),
  );
  allowed.push(path);
}
assert.deepEqual(paths, allowed.sort());
assert.deepEqual(readFileSync(dist + "NOTICE.txt"), readFileSync("NOTICE.txt"));
for (const f of files) {
  const image = readFileSync(dist + f.fileName);
  assert.deepEqual(image, f.source);
  assert.equal(image.readUInt16BE(0), 0xffd8);
  assert(
    !/<script|foreignObject|href\s*=|on\w+=|<!DOCTYPE|https?:\/\/(?!www.w3.org)|url\((?!#)/i.test(
      f.source.toString(),
    ),
  );
}
const manifest = paths.map((p) => {
  const bytes = readFileSync(dist + p);
  assert(
    !/(?:[a-z]:[\\/]+(?:Users|pythonProject)|file:\/\/|\.local-workspace|127\.0\.0\.1:|localhost:|BEGIN [A-Z ]*PRIVATE KEY|gh[pousr]_[a-z0-9]{25,}|\.env\b|内部预览)/i.test(
      bytes.toString(),
    ),
    p,
  );
  return hash(bytes) + "  " + p;
});
writeFileSync("public.sha256", manifest.join("\n") + "\n");
console.log(
  "PASS allowlist, negative cases, asset hashes and static inventory",
  paths.length,
);
