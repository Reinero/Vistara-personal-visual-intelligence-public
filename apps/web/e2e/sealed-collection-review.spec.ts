import { test, expect, Page } from "@playwright/test";
test.use({ baseURL: "http://127.0.0.1:8878" });
const headers = { Authorization: "Bearer browser-test-session" };

async function prepare(page: Page, sourceId: string) {
  const get = async (path: string) =>
    (await page.request.get(path, { headers })).json();
  const post = async (path: string, data: object) => {
    const response = await page.request.post(path, {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data,
    });
    expect(response.ok()).toBeTruthy();
    return response.json();
  };
  if (!(await get("/api/assets")).items.length) {
    for (const lib of (await get("/api/libraries")).items) {
      const job = await post("/api/libraries/scan", {
        library_id: lib.library_id,
        force_verify: true,
      });
      await expect
        .poll(async () =>
          ["PARTIAL", "SUCCEEDED"].includes(
            (await get(`/api/jobs/${job.job_id}`)).state,
          ),
        )
        .toBe(true);
    }
  }
  const source = (await get("/api/evaluation/retrieval-sources")).items.find(
    (s: { source_id: string }) => s.source_id === sourceId,
  );
  const batch = await post("/api/evaluation/retrieval-batches", {
    source_id: sourceId,
    source_version: source.source_version,
  });
  const candidates = (await get("/api/evaluation/retrieval-candidates")).items;
  const plan = await post("/api/evaluation/retrieval-plans", {
    batch_id: batch.batch_id,
    candidate_id: candidates[0].candidate_id,
    baseline_id: candidates[1].candidate_id,
  });
  const base = `/api/evaluation/retrieval-plans/${plan.plan_id}`;
  await post(base + "/lock", { expected_revision: 1 });
  await post(base + "/annotation-project", {
    expected_revision: 2,
    confirm_reservation: true,
  });
  await page.goto(`/sealed/${plan.plan_id}#token=browser-test-session`);
  await page.getByRole("button", { name: "进入计划人工采集" }).click();
  const panel = page.getByRole("region", { name: "封存人工采集" });
  await panel.getByRole("button", { name: "确认冻结查询语义" }).click();
  await expect(
    panel.getByRole("button", { name: "评分 2", exact: true }),
  ).toBeEnabled();
  return { panel, base, get, post };
}

test("switching confirmed queries over the same asset does not strand preview readiness", async ({
  page,
}) => {
  const { panel, base, get } = await prepare(page, "sealed-8");
  const second = (await get(base + "/collection")).queries[1];
  await panel.getByLabel("采集查询").selectOption(second.query_version);
  await panel.getByRole("button", { name: "确认冻结查询语义" }).click();
  await expect(
    panel.getByRole("button", { name: "评分 2", exact: true }),
  ).toBeEnabled();
  await panel.getByRole("button", { name: "评分 2", exact: true }).click();
  await expect(panel.getByText(/图片 1 · 已保存 2 分/)).toBeVisible();
  const items = (await get(base + "/collection/items")).items;
  expect(
    items.filter(
      (i: { query_version: string; state: string }) =>
        i.query_version === second.query_version && i.state === "GRADED",
    ),
  ).toHaveLength(1);
});

test("a rejected position write leaves the current preview usable", async ({
  page,
}) => {
  const { panel, base } = await prepare(page, "sealed-9");
  await page.route(`**${base}/collection/position`, async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    await route.fulfill({
      status: 409,
      json: {
        error: {
          code: "ANNOTATION_REVISION_CONFLICT",
          message: "position conflict",
        },
      },
    });
  });
  await panel.getByRole("button", { name: "下一张", exact: true }).click();
  await expect(panel.getByRole("status")).toContainText("position conflict");
  await expect(panel.getByText(/图片 1 · 未判断/)).toBeVisible();
  await expect(
    panel.getByRole("button", { name: "评分 2", exact: true }),
  ).toBeEnabled();
});

test("saved position is not reported as unknown when loading its image fails", async ({
  page,
}) => {
  const { panel, base, get } = await prepare(page, "sealed-10");
  const next = (await get(base + "/collection/items")).items[1];
  let positionWrites = 0;
  await page.route(`**${base}/collection/position`, (route) => {
    if (route.request().method() === "POST") positionWrites++;
    return route.continue();
  });
  await page.route(`**${base}/collection/items/${next.item_id}`, (route) =>
    route.abort("failed"),
  );
  await panel.getByRole("button", { name: "下一张", exact: true }).click();
  await expect(panel.getByRole("status")).toContainText(
    "操作已保存，但刷新失败",
  );
  const session = await page.evaluate(() =>
    sessionStorage.getItem("pvi.sealed.collection.view"),
  );
  expect(
    (await get(base + `/collection/position?view_session_id=${session}`))
      .item_id,
  ).toBe(next.item_id);
  expect(
    await page.evaluate(() => sessionStorage.getItem("pvi.pending")),
  ).toBeNull();
  await page.unroute(`**${base}/collection/items/${next.item_id}`);
  await expect(panel.getByText(/图片 2 · 未判断/)).toBeVisible({
    timeout: 7000,
  });
  expect(positionWrites).toBe(1);
});

test("feedback can remove a now-ineligible skip after another tab retracts confirmation", async ({
  page,
}) => {
  const { panel, base, get, post } = await prepare(page, "sealed-11");
  const query = (await get(base + "/collection")).queries[0];
  await panel.getByRole("button", { name: "反馈当前项问题" }).click();
  await panel.getByLabel("问题说明").fill("保留原反馈，取消同时跳过");
  const skip = panel.getByLabel("同时跳过当前未判断项");
  await skip.check();
  await post(`${base}/collection/queries/${query.query_version}/confirm`, {
    expected_confirmation_revision: 1,
    decision: "RETRACT",
  });
  await panel.getByRole("button", { name: "提交采集反馈" }).click();
  await expect(panel.getByLabel("采集查询")).toContainText("待人工确认");
  await expect(skip).toBeEnabled();
  await skip.uncheck();
  await panel.getByRole("button", { name: "提交采集反馈" }).click();
  await expect(
    panel.getByText("其他 · 待处理 · 保留原反馈，取消同时跳过", {
      exact: true,
    }),
  ).toBeVisible();
  const overview = await get(base + "/collection");
  expect(overview.issues).toHaveLength(1);
  expect(overview.project.progress.skipped).toBe(0);
});
