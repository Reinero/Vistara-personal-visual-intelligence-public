import { test, expect } from "@playwright/test";
const base = "http://127.0.0.1:8880";
const headers = { Authorization: "Bearer browser-test-session" };
test("album reads fail closed and preview freezes its library draft", async ({
  page,
}) => {
  async function post(path: string, data: object) {
    const r = await page.request.post(base + path, {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data,
    });
    expect(r.ok(), await r.text()).toBeTruthy();
    return r.json();
  }
  const rebuild = await post("/api/tags/projections/rebuild", {});
  await expect
    .poll(
      async () =>
        (
          await (
            await page.request.get(base + "/api/jobs/" + rebuild.job_id, {
              headers,
            })
          ).json()
        ).state,
    )
    .toBe("SUCCEEDED");
  await expect
    .poll(
      async () =>
        (
          await (
            await page.request.get(base + "/api/tags/projection-state", {
              headers,
            })
          ).json()
        ).current,
    )
    .toBeTruthy();
  async function album(name: string) {
    const definition = {
      version: 1,
      name,
      query_schema_version: 2,
      label_scope: "CONFIRMED",
      filter_expression: {
        ast_version: 1,
        tag_source: null,
        root: { kind: "predicate", field: "user", value: "hidden" },
      },
      library_scope: { mode: "ALL_ENABLED", ids: [] },
      include_hidden: true,
      sort: "imported_desc",
    };
    const p = await post("/api/albums/preview", { definition });
    return post("/api/albums", {
      definition: p.definition,
      preview_token: p.preview_token,
    });
  }
  const a = await album("读取隔离 A"),
    b = await album("读取隔离 B");
  await page.goto(base + `/albums/${a.album_id}#token=browser-test-session`);
  const panel = page.getByRole("region", { name: "智能相册" });
  await expect(panel.getByLabel("相册名称", { exact: true })).toHaveValue(
    a.name,
  );
  await page.route(`**/api/albums/${b.album_id}`, (route) =>
    route.fulfill({
      status: 503,
      contentType: "application/json",
      body: JSON.stringify({
        error: { code: "READ_UNAVAILABLE", message: "synthetic read failure" },
      }),
    }),
  );
  await panel.getByRole("button", { name: /读取隔离 B ·/ }).click();
  await expect(
    panel.getByRole("button", { name: "重新读取相册定义" }),
  ).toBeEnabled();
  await expect(panel.getByRole("button", { name: "仅保存名称" })).toHaveCount(
    0,
  );
  await expect(
    panel.getByRole("button", { name: "保存相册规则", exact: true }),
  ).toBeDisabled();
  await expect(panel.getByLabel("相册名称", { exact: true })).toBeDisabled();
  await page.unroute(`**/api/albums/${b.album_id}`);
  await panel.getByRole("button", { name: "重新读取相册定义" }).click();
  await expect(panel.getByLabel("相册名称", { exact: true })).toHaveValue(
    b.name,
  );
  let release!: () => void, received!: () => void;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  const requested = new Promise<void>((resolve) => {
    received = resolve;
  });
  await page.route("**/api/albums/preview", async (route) => {
    const response = await route.fetch();
    received();
    await held;
    await route.fulfill({
      response,
      json: {
        ...(await response.json()),
        count: null,
        unknown_count: null,
        count_status: "UNAVAILABLE",
      },
    });
  });
  await panel
    .getByRole("button", { name: "预览相册规则", exact: true })
    .click();
  await requested;
  await expect(
    panel.getByRole("button", { name: "相册图库范围", exact: true }),
  ).toBeDisabled();
  await expect(panel.getByLabel("相册名称", { exact: true })).toBeDisabled();
  release();
  await expect(panel.getByText(/预览未完成计数/)).toBeVisible();
  await expect(
    panel.getByRole("button", { name: "保存相册规则", exact: true }),
  ).toBeEnabled();
  await panel
    .getByLabel("相册名称", { exact: true })
    .fill("改变草稿使预览失效");
  await expect(
    panel.getByRole("button", { name: "保存相册规则", exact: true }),
  ).toBeDisabled();
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBeTruthy();
});

test("unknown album save can retry reentered input after a wrong reconstruction without storing plaintext", async ({
  page,
}) => {
  await page.goto(base + "/albums#token=browser-test-session");
  const panel = page.getByRole("region", { name: "智能相册" });
  const rebuild = await page.request.post(
    base + "/api/tags/projections/rebuild",
    {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data: {},
    },
  );
  expect(rebuild.ok()).toBeTruthy();
  const build = await rebuild.json();
  await expect
    .poll(
      async () =>
        (
          await (
            await page.request.get(base + "/api/jobs/" + build.job_id, {
              headers,
            })
          ).json()
        ).state,
    )
    .toBe("SUCCEEDED");
  await expect
    .poll(
      async () =>
        (
          await (
            await page.request.get(base + "/api/tags/projection-state", {
              headers,
            })
          ).json()
        ).current,
    )
    .toBeTruthy();
  const originalName = "不得持久化的相册名称";
  await panel.getByLabel("相册名称", { exact: true }).fill(originalName);
  await panel.getByLabel("相册条件", { exact: true }).fill("user:hidden");
  await panel
    .getByRole("button", { name: "预览相册规则", exact: true })
    .click();
  await expect(
    panel.getByRole("button", { name: "保存相册规则", exact: true }),
  ).toBeEnabled();
  await page.route("**/api/albums", (route) =>
    route.request().method() === "POST" ? route.abort() : route.continue(),
  );
  await panel
    .getByRole("button", { name: "保存相册规则", exact: true })
    .click();
  await expect(
    panel.getByRole("button", { name: "查证相册修改" }),
  ).toBeVisible();
  const stored = await page.evaluate(() =>
    JSON.stringify({ ...sessionStorage }),
  );
  expect(stored).not.toContain(originalName);
  expect(stored).not.toContain("user:hidden");
  await page.unroute("**/api/albums");
  await page.reload();
  await page.goto(base + "/albums#token=browser-test-session");
  await panel.getByRole("button", { name: "查证相册修改" }).click();
  await panel
    .getByLabel("相册名称", { exact: true })
    .fill("重新填写错误的名称");
  await panel.getByLabel("相册条件", { exact: true }).fill("user:hidden");
  await panel
    .getByRole("button", { name: "按重新填写的原输入同键重试" })
    .click();
  await expect(
    panel.getByRole("status").filter({ hasText: "请先查证上一次修改" }),
  ).toBeVisible();
  await panel.getByLabel("相册名称", { exact: true }).fill(originalName);
  await panel
    .getByRole("button", { name: "按重新填写的原输入同键重试" })
    .click();
  await expect(panel.getByRole("button", { name: "查证相册修改" })).toHaveCount(
    0,
  );
  await expect(panel.getByRole("button", { name: "仅保存名称" })).toBeVisible();
});
