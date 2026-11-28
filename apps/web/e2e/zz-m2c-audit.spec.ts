import { test, expect, Page } from "@playwright/test";
const base = "http://127.0.0.1:8880";
const headers = { Authorization: "Bearer browser-test-session" };
async function post(page: Page, path: string, data: object) {
  const r = await page.request.post(base + path, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data,
  });
  expect(r.ok(), await r.text()).toBeTruthy();
  return r.json();
}
async function createAlbum(page: Page, name: string) {
  const job = await post(page, "/api/tags/projections/rebuild", {});
  await expect
    .poll(
      async () =>
        (
          await (
            await page.request.get(base + "/api/jobs/" + job.job_id, {
              headers,
            })
          ).json()
        ).state,
    )
    .toBe("SUCCEEDED");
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
  const p = await post(page, "/api/albums/preview", { definition });
  return post(page, "/api/albums", {
    definition: p.definition,
    preview_token: p.preview_token,
  });
}
test("late members cannot reappear after archive and changed rule requires definition refresh", async ({
  page,
}) => {
  const a = await createAlbum(page, "并发成员审查");
  await page.goto(base + `/albums/${a.album_id}#token=browser-test-session`);
  const panel = page.getByRole("region", { name: "智能相册" });
  await expect(panel.getByText(/匹配 \d+ 张 · 尚未判定/)).toBeVisible();
  let release!: () => void, reached!: () => void;
  const held = new Promise<void>((r) => (release = r)),
    requested = new Promise<void>((r) => (reached = r));
  await page.route(`**/api/albums/${a.album_id}/items`, async (route) => {
    const response = await route.fetch();
    reached();
    await held;
    await route.fulfill({
      response,
      json: { ...(await response.json()), count: 777 },
    });
  });
  await panel
    .getByRole("button", { name: "刷新相册成员", exact: true })
    .click();
  await requested;
  await expect(
    panel.getByRole("button", { name: "刷新相册成员", exact: true }),
  ).toBeDisabled();
  await panel.getByRole("button", { name: "归档相册", exact: true }).click();
  await expect(
    panel.getByRole("button", { name: "恢复相册", exact: true }),
  ).toBeVisible();
  const delivered = page.waitForResponse((r) =>
    r.url().endsWith(`/api/albums/${a.album_id}/items`),
  );
  release();
  await delivered;
  await expect(panel.getByText(/匹配 777 张/)).toHaveCount(0);
  await page.unroute(`**/api/albums/${a.album_id}/items`);
  await panel.getByRole("button", { name: "恢复相册", exact: true }).click();
  await expect(
    panel.getByRole("button", { name: "归档相册", exact: true }),
  ).toBeVisible();
  const latest = await (
    await page.request.get(base + `/api/albums/${a.album_id}`, { headers })
  ).json();
  await post(page, `/api/albums/${a.album_id}/update`, {
    name: "其他页的新规则版本",
    expected_revision: latest.revision,
  });
  await panel
    .getByRole("button", { name: "刷新相册成员", exact: true })
    .click();
  await expect(
    panel.getByRole("status").filter({ hasText: "相册定义已在其他标签页更改" }),
  ).toBeVisible();
  await expect(panel.getByText(/匹配 \d+ 张 · 尚未判定/)).toHaveCount(0);
  await panel.getByRole("button", { name: "刷新定义与版本" }).click();
  await expect(panel.getByLabel("相册名称", { exact: true })).toHaveValue(
    "其他页的新规则版本",
  );
});
test("receipt recovery loads saved album even when list refresh fails", async ({
  page,
}) => {
  await createAlbum(page, "恢复前准备投影");
  await page.goto(base + "/albums#token=browser-test-session");
  const panel = page.getByRole("region", { name: "智能相册" });
  await panel.getByLabel("相册名称", { exact: true }).fill("回执后列表故障");
  await panel.getByLabel("相册条件", { exact: true }).fill("user:hidden");
  await panel
    .getByRole("button", { name: "预览相册规则", exact: true })
    .click();
  await expect(
    panel.getByRole("button", { name: "保存相册规则", exact: true }),
  ).toBeEnabled();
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
  await page.route("**/api/albums?*", (route) =>
    route.fulfill({
      status: 503,
      json: {
        error: { code: "SYNTHETIC_FAILURE", message: "合成列表读取失败" },
      },
    }),
  );
  await panel.getByRole("button", { name: "查证相册修改" }).click();
  await expect(panel.getByRole("button", { name: "查证相册修改" })).toHaveCount(
    0,
  );
  await expect(panel.getByRole("button", { name: "仅保存名称" })).toBeVisible();
  await expect(panel.getByLabel("相册名称", { exact: true })).toHaveValue(
    "回执后列表故障",
  );
});

test("invalid durable rule opens a repair draft without executing missing or malformed conditions", async ({
  page,
}) => {
  const a = await createAlbum(page, "无效规则恢复");
  let membersRead = 0;
  page.on("request", (r) => {
    if (r.url().includes(`/api/albums/${a.album_id}/items`)) membersRead++;
  });
  // Metadata remains readable while the persisted rule is structurally invalid.
  await page.route(`**/api/albums/${a.album_id}`, async (route) => {
    const response = await route.fetch();
    await route.fulfill({
      response,
      json: {
        ...(await response.json()),
        reason_code: "QUERY_INVALID",
        definition: {
          filter_expression: { root: { kind: "group", children: null } },
        },
      },
    });
  });
  await page.goto(base + `/albums/${a.album_id}#token=browser-test-session`);
  const panel = page.getByRole("region", { name: "智能相册" });
  await expect(
    panel.getByRole("status").filter({ hasText: "已保存规则无效" }),
  ).toBeVisible();
  await expect(panel.getByLabel("相册名称", { exact: true })).toHaveValue(
    a.name,
  );
  await expect(panel.getByLabel("相册条件", { exact: true })).toHaveValue("");
  await expect(
    panel.getByRole("button", { name: "刷新相册成员", exact: true }),
  ).toBeDisabled();
  await expect(
    panel.getByRole("button", { name: "保存相册规则", exact: true }),
  ).toBeDisabled();
  await expect(
    panel.getByRole("button", { name: "归档相册", exact: true }),
  ).toBeEnabled();
  expect(membersRead).toBe(0);
  await panel.getByLabel("相册条件", { exact: true }).fill("user:hidden");
  await panel
    .getByRole("button", { name: "预览相册规则", exact: true })
    .click();
  await expect(
    panel.getByRole("button", { name: "保存相册规则", exact: true }),
  ).toBeEnabled();
  const saved = page.waitForRequest(
    (r) =>
      r.url().endsWith(`/api/albums/${a.album_id}/update`) &&
      r.method() === "POST",
  );
  await panel
    .getByRole("button", { name: "保存相册规则", exact: true })
    .click();
  expect((await saved).postDataJSON().expected_revision).toBe(a.revision);
  await expect(
    panel.getByRole("status").filter({ hasText: "修改已保存" }),
  ).toBeVisible();
  await expect(
    panel.getByRole("button", { name: "刷新相册成员", exact: true }),
  ).toBeEnabled();
});

test("archived invalid definitions preserve metadata recovery despite precedence reason", async ({
  page,
}) => {
  const a = await createAlbum(page, "归档坏规则恢复");
  await page.route(`**/api/albums/${a.album_id}`, async (route) => {
    const response = await route.fetch();
    await route.fulfill({
      response,
      json: {
        ...(await response.json()),
        state: "ARCHIVED",
        reason_code: "ALBUM_ARCHIVED",
        definition: {
          filter_expression: { root: { kind: "group", children: null } },
        },
      },
    });
  });
  await page.goto(base + `/albums/${a.album_id}#token=browser-test-session`);
  const panel = page.getByRole("region", { name: "智能相册" });
  await expect(
    panel.getByRole("status").filter({ hasText: "已保存规则无效" }),
  ).toBeVisible();
  await expect(panel.getByLabel("相册名称", { exact: true })).toHaveValue(
    a.name,
  );
  await expect(panel.getByLabel("相册条件", { exact: true })).toHaveValue("");
  await expect(
    panel.getByRole("button", { name: "仅保存名称", exact: true }),
  ).toBeEnabled();
  await expect(
    panel.getByRole("button", { name: "刷新相册成员", exact: true }),
  ).toBeDisabled();
});

test("late initial catalog hydration refreshes saved members without replacing an edited draft", async ({
  page,
}) => {
  const a = await createAlbum(page, "初始化读取竞态");
  let release!: () => void;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route("**/api/state/revisions", async (route) => {
    const response = await route.fetch();
    await held;
    await route.fulfill({ response });
  });
  try {
    await page.goto(base + `/albums/${a.album_id}#token=browser-test-session`);
    const panel = page.getByRole("region", { name: "智能相册" });
    await expect(panel.getByLabel("相册名称", { exact: true })).toHaveValue(
      "初始化读取竞态",
    );
    await panel
      .getByLabel("相册名称", { exact: true })
      .fill("待保存草稿不得覆盖");
    release();
    await expect(panel.getByText(/匹配 \d+ 张 · 尚未判定/)).toBeVisible();
    await expect(panel.getByLabel("相册名称", { exact: true })).toHaveValue(
      "待保存草稿不得覆盖",
    );
  } finally {
    release();
  }
});
