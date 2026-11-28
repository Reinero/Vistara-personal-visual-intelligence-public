import { test, expect } from "@playwright/test";
import { ensureSyntheticSourcePublished } from "./synthetic-source-fixture";
const base = "http://127.0.0.1:8880";
const headers = { Authorization: "Bearer browser-test-session" };
test("dynamic album previews, recovers lost save, conflicts, archives and shares filters", async ({
  page,
  context,
}) => {
  await ensureSyntheticSourcePublished(page);
  async function get(path: string) {
    const r = await page.request.get(base + path, { headers });
    expect(r.ok()).toBeTruthy();
    return r.json();
  }
  async function post(path: string, data: object) {
    const r = await page.request.post(base + path, {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data,
    });
    expect(r.ok(), await r.text()).toBeTruthy();
    return r.json();
  }
  const slug = "album_" + crypto.randomUUID().replaceAll("-", "");
  const concept = await post("/api/tags/concepts", {
    canonical_name: "相册合成概念",
    slug,
    type: "general",
  });
  const assets = await get("/api/assets");
  for (const a of assets.items)
    await post("/api/tags/corrections", {
      asset_id: a.asset_id,
      target_key: { concept_id: concept.concept_id },
      action: "ADD_CONFIRMED",
      expected_target_revision: 0,
    });
  await expect
    .poll(async () => (await get("/api/tags/projection-state")).current)
    .toBeTruthy();
  await page.goto(base + "/albums#token=browser-test-session");
  const panel = page.getByRole("region", { name: "智能相册" });
  await panel.getByLabel("相册名称", { exact: true }).fill("合成动态相册");
  await panel.getByLabel("相册条件", { exact: true }).fill("canonical:" + slug);
  await panel
    .getByRole("button", { name: "预览相册规则", exact: true })
    .click();
  await expect(panel.getByText(/预览匹配 6 张/)).toBeVisible();
  await page.route("**/api/albums", async (route) => {
    if (route.request().method() === "POST") {
      await route.fetch();
      await route.abort();
    } else await route.continue();
  });
  await panel
    .getByRole("button", { name: "保存相册规则", exact: true })
    .click();
  await expect(
    panel.getByRole("button", { name: "查证相册修改" }),
  ).toBeVisible();
  await page.unroute("**/api/albums");
  await page.reload();
  await page.goto(base + "/albums#token=browser-test-session");
  await panel.getByRole("button", { name: "查证相册修改" }).click();
  await expect(panel.getByLabel("相册名称", { exact: true })).toHaveValue(
    "合成动态相册",
  );
  await panel
    .getByRole("button", { name: "刷新相册成员", exact: true })
    .click();
  await expect(panel.locator(".asset")).toHaveCount(6);
  await panel.getByText("为何命中", { exact: true }).first().click();
  await expect(panel.getByText(/人工确认/).first()).toBeVisible();
  const album = (await get("/api/albums")).items.find(
    (a: { name: string }) => a.name === "合成动态相册",
  );
  await post(`/api/albums/${album.album_id}/update`, {
    expected_revision: album.revision,
    name: "另一个标签页改名",
  });
  await panel.getByLabel("相册名称", { exact: true }).fill("旧页面意图");
  await panel.getByRole("button", { name: "仅保存名称" }).click();
  await expect(
    panel
      .getByRole("status")
      .filter({ hasText: /要求|冲突|revision/ })
      .first(),
  ).toBeVisible();
  await expect(panel.getByLabel("相册名称", { exact: true })).toHaveValue(
    "旧页面意图",
  );
  await panel.getByRole("button", { name: "刷新定义与版本" }).click();
  await expect(panel.getByLabel("相册名称", { exact: true })).toHaveValue(
    "另一个标签页改名",
  );
  await panel.getByRole("button", { name: "归档相册", exact: true }).click();
  await expect(
    panel.getByRole("button", { name: "刷新相册成员" }),
  ).toBeDisabled();
  await panel.getByRole("button", { name: "恢复相册", exact: true }).click();
  await expect(
    panel.getByRole("button", { name: "刷新相册成员" }),
  ).toBeEnabled();
  await page.locator("aside").getByRole("button", { name: /搜索/ }).click();
  await page
    .getByLabel("搜索硬筛选条件", { exact: true })
    .fill("canonical:" + slug);
  await page.getByRole("button", { name: "搜索", exact: true }).click();
  await expect(page.locator("main .gallery:visible .asset")).toHaveCount(6);
  await page
    .locator("aside")
    .getByRole("button", { name: "图库", exact: true })
    .click();
  await page.getByText("标签筛选", { exact: true }).click();
  await page
    .getByLabel("图库筛选条件", { exact: true })
    .fill("NOT canonical:" + slug);
  await page.getByRole("button", { name: "应用图库筛选" }).click();
  await expect(page.locator("main .gallery:visible .asset")).toHaveCount(0);
  await page.setViewportSize({ width: 390, height: 844 });
  const overflow = await page.evaluate(() =>
    [...document.querySelectorAll("main *")]
      .filter(
        (e) =>
          e.getBoundingClientRect().right > innerWidth + 1 &&
          e.getBoundingClientRect().width > 0,
      )
      .map((e) => ({
        tag: e.tagName,
        class: e.className,
        text: e.textContent?.slice(0, 90),
        right: e.getBoundingClientRect().right,
      }))
      .slice(-12),
  );
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
    JSON.stringify(overflow),
  ).toBeTruthy();
  expect(context.pages().length).toBeGreaterThan(0);
});
