import { test, expect } from "@playwright/test";
test("search result keeps applied label scope when the next draft changes", async ({
  page,
}) => {
  const base = "http://127.0.0.1:8880";
  const response = await page.request.get(base + "/api/assets", {
    headers: { Authorization: "Bearer browser-test-session" },
  });
  const asset = (await response.json()).items[0];
  await page.route("**/api/search/hybrid", (route) =>
    route.fulfill({
      json: {
        results: [
          {
            ...asset,
            semantic_score: 0.5,
            visual_rank: 1,
            matched_evidence: [],
            channel_ranks: { visual: 1, tags: null },
          },
        ],
        generation_id: "synthetic",
        encoder_fingerprint: "synthetic",
        warnings: [],
        returned_count: 1,
      },
    }),
  );
  await page.goto(base + "/search#token=browser-test-session");
  await page
    .getByLabel("搜索硬筛选条件", { exact: true })
    .fill("raw_tag:applied");
  await page.getByRole("button", { name: "搜索", exact: true }).click();
  await expect(page.getByText(/已应用有效标签.*raw_tag:applied/)).toBeVisible();
  await page.getByLabel("搜索标签范围").selectOption("CONFIRMED");
  await page.getByLabel("搜索硬筛选条件", { exact: true }).fill("raw_tag:next");
  await expect(page.getByText(/已应用有效标签.*raw_tag:applied/)).toBeVisible();
  await page.getByText("为何命中", { exact: true }).click();
  await expect(
    page.getByText("由视觉通道召回；当前没有正向标签命中证据。"),
  ).toBeVisible();
});
