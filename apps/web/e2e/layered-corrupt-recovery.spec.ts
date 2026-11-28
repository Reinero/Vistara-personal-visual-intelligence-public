import { test, expect, type Page } from "@playwright/test";
import { readFileSync, writeFileSync, realpathSync, lstatSync } from "node:fs";
import { dirname, basename, resolve, relative, sep, isAbsolute } from "node:path";
import { tmpdir } from "node:os";
import { createHash } from "node:crypto";
const base = "http://127.0.0.1:8885",
  headers = { Authorization: "Bearer browser-test-session" };
async function post(page: Page, path: string, data: object) {
  const r = await page.request.post(base + path, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data,
  });
  expect(r.ok(), await r.text()).toBeTruthy();
  return r.json();
}
async function get(page: Page, path: string) {
  const r = await page.request.get(base + path, { headers });
  expect(r.ok(), await r.text()).toBeTruthy();
  return r.json();
}
async function corruptGeneratedRendition(page: Page) {
  await post(page, "/api/__fixture/control", { paused: false });
  const listing = await post(page, "/api/browse/assets", {}),
    id = listing.items[0].asset_id;
  const read = async () =>
    (
      await post(page, "/api/browse/renditions/query", {
        origin: { kind: "CATALOG", filters: {} },
        asset_ids: [id],
      })
    ).items[0];
  let item = await read();
  const accepted = await post(page, "/api/browse/renditions", {
    ticket: item.media_ticket,
    recipe_id: "fit1600",
  });
  await expect
    .poll(async () => (await get(page, "/api/jobs/" + accepted.job_id)).state, {
      timeout: 20000,
    })
    .toBe("SUCCEEDED");
  item = await read();
  expect(item.renditions.fit1600.state).toBe("READY");
  const detail = await get(page, "/api/assets/" + id);
  const source = detail.files.find(
    (f: { file_id: string }) => f.file_id === item.file_id,
  ).normalized_path;
  // Locate the exact fixture ancestor; nested source directories are valid.
  // Resolving first prevents a link from disguising a path outside TEMP.
  const temp = realpathSync(tmpdir()), sourceReal = realpathSync(source);
  const inside = (parent: string, child: string) => {
    const part = relative(parent, child);
    return !!part && !isAbsolute(part) && part !== ".." && !part.startsWith(".." + sep);
  };
  expect(inside(temp, sourceReal)).toBe(true);
  let root: string | null = null;
  for (let candidate = dirname(sourceReal); candidate !== temp && dirname(candidate) !== candidate; candidate = dirname(candidate)) {
    if (/^pvi-e2e-[^\\/]+$/.test(basename(candidate)) && relative(temp, candidate) === basename(candidate)) {
      root = candidate;
      break;
    }
  }
  if (!root) throw new Error("Source is not inside an exact TEMP/pvi-e2e-* fixture");
  expect(relative(temp, root)).toMatch(/^pvi-e2e-[^\\/]+$/);
  const fixtureSource = realpathSync(resolve(root, "source"));
  expect(relative(root, fixtureSource)).toBe("source");
  expect(inside(fixtureSource, sourceReal)).toBe(true);
  const cachePath = resolve(root, "data", "renditions-cache");
  expect(lstatSync(cachePath).isDirectory()).toBe(true);
  expect(lstatSync(cachePath).isSymbolicLink()).toBe(false);
  const cache = realpathSync(cachePath);
  expect(relative(root, cache)).toBe(["data", "renditions-cache"].join(sep));
  const meta = item.renditions.fit1600;
  expect(meta.recipe_key).toMatch(/^[a-f0-9]{64}$/);
  expect(meta.content_hash).toMatch(/^[a-f0-9]{64}$/);
  const file = resolve(cache, `${meta.recipe_key}-${meta.content_hash}.bin`);
  expect(dirname(realpathSync(file))).toBe(cache);
  expect(lstatSync(file).isSymbolicLink()).toBe(false);
  const original = readFileSync(file),
    sourceHash = createHash("sha256")
      .update(readFileSync(source))
      .digest("hex");
  expect(createHash("sha256").update(original).digest("hex")).toBe(
    meta.content_hash,
  );
  const damaged = Buffer.from(original);
  damaged[damaged.length - 1] ^= 1;
  writeFileSync(file, damaged);
  expect((await read()).renditions.fit1600.state).toBe("READY");
  const broken = await page.request.get(base + "/api/browse/media", {
    headers,
    params: { ticket: item.media_ticket, variant: "fit1600" },
  });
  expect(broken.status()).toBe(409);
  expect((await broken.json()).error.code).toBe("RENDITION_CORRUPT");
  return {
    id,
    restore: () => {
      writeFileSync(file, original);
      expect(
        createHash("sha256").update(readFileSync(source)).digest("hex"),
      ).toBe(sourceHash);
    },
  };
}
async function start(page: Page) {
  await page.route("**/api/capabilities", async (route) => {
    const response = await route.fetch(),
      data = await response.json();
    data.features.continuous_browse_v1.available = true;
    data.features.layered_browse_v1.available = true;
    await route.fulfill({ response, json: data });
  });
  await page.goto(base + "/browse#token=browser-test-session");
  await expect(page.locator(".browse-card")).toHaveCount(30);
}
test("P3 viewer retries an actual corrupt READY rendition by queueing repair, not a READY early return", async ({
  page,
}) => {
  const fixture = await corruptGeneratedRendition(page);
  try {
    let preparations = 0;
    page.on("request", (r) => {
      if (r.url().endsWith("/api/browse/renditions") && r.method() === "POST")
        preparations++;
    });
    await start(page);
    await page.locator(`[data-browse-asset="${fixture.id}"]`).click();
    const retry = page.getByRole("button", { name: "重试准备清晰预览" });
    await expect(retry).toBeVisible();
    const before = preparations;
    await retry.click();
    await expect.poll(() => preparations).toBeGreaterThan(before);
    await expect
      .poll(
        async () =>
          Number(
            await page
              .getByLabel("图片画布")
              .locator("canvas")
              .getAttribute("width"),
          ),
        { timeout: 20000 },
      )
      .toBeGreaterThan(512);
    await expect(retry).toHaveCount(0);
  } finally {
    fixture.restore();
  }
});
test.describe("high-DPR grid repair", () => {
  test.use({ deviceScaleFactor: 2 });
  test("P3 grid repair submits before re-reading broken READY bytes and keeps its fixed canvas host", async ({
    page,
  }) => {
    const fixture = await corruptGeneratedRendition(page);
    try {
      let preparations = 0;
      page.on("request", (r) => {
        if (r.url().endsWith("/api/browse/renditions") && r.method() === "POST")
          preparations++;
      });
      await start(page);
      const card = page.locator(`[data-browse-asset="${fixture.id}"]`);
      await card.scrollIntoViewIfNeeded();
      await expect(card.locator(".rendition-canvas-host canvas")).toBeVisible();
      await page.getByLabel("列表预览大小").fill("350");
      await expect(card.locator(".rendition-message")).toContainText("重试");
      const before = preparations;
      await card.locator(".rendition-message").click();
      await expect.poll(() => preparations).toBeGreaterThan(before);
      await expect
        .poll(
          async () =>
            Number(
              await card
                .locator(".rendition-canvas-host canvas")
                .getAttribute("width"),
            ),
          { timeout: 20000 },
        )
        .toBeGreaterThan(512);
      await expect(card.locator(".rendition-message")).toHaveCount(0);
      await expect(card.locator(".rendition-canvas-host canvas")).toBeVisible();
      expect(page.url()).toContain("/browse");
    } finally {
      fixture.restore();
    }
  });
});
