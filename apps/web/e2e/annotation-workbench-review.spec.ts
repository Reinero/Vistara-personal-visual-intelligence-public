import { test, expect, Page } from "@playwright/test";

test.use({ baseURL: "http://127.0.0.1:8878" });
const headers = { Authorization: "Bearer browser-test-session" };

async function setup(page: Page) {
  const response = await page.request.post(
    "/api/evaluation/annotation-projects",
    {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data: {
        name: "B 对抗复核",
        source: { template_id: "synthetic-b", template_version: "1" },
      },
    },
  );
  expect(response.ok()).toBeTruthy();
  const { project_id } = await response.json();
  const base = `/api/evaluation/annotation-projects/${project_id}`;
  const get = async (path: string) =>
    (await page.request.get(path, { headers })).json();
  await expect.poll(async () => (await get(base)).state).toBe("DRAFT");
  const pair = (await get(base + "/cluster-candidates")).items[0];
  const url = `/annotations/${project_id}#token=browser-test-session`;
  return { base, get, pair, url };
}

test("expanded candidate pages survive background refresh", async ({
  page,
}) => {
  const { base, pair, url } = await setup(page);
  let firstPages = 0;
  await page.route(`**${base}/cluster-candidates?*`, async (route) => {
    const second = new URL(route.request().url()).searchParams.has("cursor");
    if (!second) firstPages++;
    await route.fulfill({
      json: {
        items: Array.from({ length: 12 }, (_, i) => ({
          ...pair,
          pair_id: `pair-${i + (second ? 12 : 0)}`,
        })),
        next_cursor: second ? null : "second-page",
      },
    });
  });
  await page.goto(url);
  const panel = page.locator(".annotation-workbench");
  await expect(
    panel.getByRole("button", { name: "不同图", exact: true }),
  ).toHaveCount(12);
  await panel
    .getByRole("button", { name: "加载更多候选", exact: true })
    .click();
  await expect(
    panel.getByRole("button", { name: "不同图", exact: true }),
  ).toHaveCount(24);
  const before = firstPages;
  const refreshed = page.waitForResponse(
    (r) =>
      r.url().includes("/cluster-candidates?") && !r.url().includes("cursor="),
  );
  await expect.poll(() => firstPages).toBeGreaterThan(before);
  await (await refreshed).finished();
  await page.evaluate(
    () =>
      new Promise<void>((resolve) =>
        requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
      ),
  );
  await expect(
    panel.getByRole("button", { name: "不同图", exact: true }),
  ).toHaveCount(24);
});

test("late candidate page cannot cross the current decision filter", async ({
  page,
}) => {
  const { base, pair, url } = await setup(page);
  let release!: () => void;
  let pageRequested = false;
  const wait = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route(`**${base}/cluster-candidates?*`, async (route) => {
    const params = new URL(route.request().url()).searchParams;
    if (params.get("state") === "DIFFERENT") {
      await route.fulfill({ json: { items: [], next_cursor: null } });
      return;
    }
    const second = params.has("cursor");
    if (second) {
      pageRequested = true;
      await wait;
    }
    await route.fulfill({
      json: {
        items: Array.from({ length: 12 }, (_, i) => ({
          ...pair,
          pair_id: `pair-${i + (second ? 12 : 0)}`,
        })),
        next_cursor: second ? null : "second-page",
      },
    });
  });
  await page.goto(url);
  const panel = page.locator(".annotation-workbench");
  await panel
    .getByRole("button", { name: "加载更多候选", exact: true })
    .click();
  await expect.poll(() => pageRequested).toBe(true);
  await panel.getByLabel("候选判断筛选").selectOption("DIFFERENT");
  await expect(
    panel.getByRole("button", { name: "不同图", exact: true }),
  ).toHaveCount(0);
  const completed = page.waitForResponse((r) =>
    r.url().includes("cursor=second-page"),
  );
  release();
  await (await completed).finished();
  await page.evaluate(
    () =>
      new Promise<void>((resolve) =>
        requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
      ),
  );
  await expect(
    panel.getByRole("button", { name: "不同图", exact: true }),
  ).toHaveCount(0);
});

test("lost pair review response survives reload and same-key recovery once", async ({
  page,
}) => {
  const { base, get, pair, url } = await setup(page);
  let drop = true;
  const keys: string[] = [];
  await page.route(
    `**${base}/cluster-candidates/${pair.pair_id}/review`,
    async (route) => {
      keys.push(route.request().headers()["idempotency-key"]);
      if (drop) {
        drop = false;
        await route.fetch();
        await route.abort("failed");
      } else await route.continue();
    },
  );
  await page.goto(url);
  // This case drops a review response, not the initial automatic position write.
  // Item publication follows successful position persistence in AnnotationPage.
  await expect(
    page.getByRole("button", { name: "放大查看标注图片", exact: true }),
  ).toBeVisible();
  await expect
    .poll(() => page.evaluate(() => sessionStorage.getItem("pvi.pending")))
    .toBeNull();
  await page
    .locator(".annotation-workbench")
    .getByRole("button", { name: "不同图", exact: true })
    .click();
  await expect(
    page.getByRole("button", { name: "重试原评测操作", exact: true }),
  ).toBeVisible();
  await page.goto(url);
  await page
    .getByRole("button", { name: "重试原评测操作", exact: true })
    .click();
  await expect(page.getByText("原操作已确认", { exact: true })).toBeVisible();
  expect(keys).toHaveLength(2);
  expect(keys[0]).toBe(keys[1]);
  const saved = (await get(base + "/cluster-candidates")).items[0];
  expect(saved.decision).toBe("DIFFERENT");
  expect(saved.revision).toBe(1);
  expect(
    await page.evaluate(() =>
      sessionStorage.getItem("pvi.annotation.bpending"),
    ),
  ).toBeNull();
  expect(
    await page.evaluate(() => sessionStorage.getItem("pvi.pending")),
  ).toBeNull();
});
