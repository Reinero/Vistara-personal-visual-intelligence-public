import { test, expect, Page } from "@playwright/test";
test.use({ baseURL: "http://127.0.0.1:8878" });
const headers = { Authorization: "Bearer browser-test-session" };
const P = "/api/evaluation/retrieval-plans";

async function create(page: Page, sourceId: string) {
  const get = async (path: string) =>
    (await page.request.get(path, { headers })).json();
  // B's disable/enable regression deliberately leaves files REVERIFY_REQUIRED.
  // Restore the shared synthetic fixture through the production scan workflow.
  if (!(await get("/api/assets")).items.length) {
    for (const library of (await get("/api/libraries")).items) {
      const response = await page.request.post("/api/libraries/scan", {
        headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
        data: { library_id: library.library_id, force_verify: true },
      });
      expect(response.ok()).toBeTruthy();
      const job = await response.json();
      await expect
        .poll(async () =>
          ["SUCCEEDED", "PARTIAL"].includes(
            (await get(`/api/jobs/${job.job_id}`)).state,
          ),
        )
        .toBe(true);
      // The fixture deliberately includes broken.jpg; all six real images must recover.
      await expect
        .poll(async () => (await get("/api/assets")).items.length)
        .toBe(6);
    }
  }
  const previous = (await get("/api/evaluation/retrieval-batches")).items.map(
    (v: { batch_id: string }) => v.batch_id,
  );
  await page.goto("/sealed#token=browser-test-session");
  await page.getByLabel("受控来源").selectOption(sourceId);
  await page.getByRole("button", { name: "登记测试批", exact: true }).click();
  await expect(
    page.getByRole("status").filter({ hasText: "操作已确认" }),
  ).toBeVisible();
  const batch = (await get("/api/evaluation/retrieval-batches")).items.find(
    (v: { batch_id: string }) => !previous.includes(v.batch_id),
  );
  await page.getByLabel("测试批", { exact: true }).selectOption(batch.batch_id);
  const candidates = (await get("/api/evaluation/retrieval-candidates")).items;
  await page.getByLabel("候选模型").selectOption(candidates[0].candidate_id);
  await page.getByLabel("基线模型").selectOption(candidates[1].candidate_id);
  await page.getByRole("button", { name: "创建计划", exact: true }).click();
  const row = page
    .locator(".sealed-plan-row")
    .filter({ hasText: "草案" })
    .last();
  await row.getByRole("button", { name: "锁定候选与协议" }).click();
  const plan = (await get(P)).items.find(
    (v: { batch_id: string }) => v.batch_id === batch.batch_id,
  );
  await expect(
    page
      .locator(".sealed-plan-row")
      .filter({ hasText: plan.plan_id.slice(0, 8) }),
  ).toContainText("已锁定");
  return { plan, get };
}

test("formal sealed registration lock reservation and plan-only read workspace", async ({
  page,
}) => {
  const { plan, get } = await create(page, "sealed-1");
  await expect(page.getByText("封存合成查询 1", { exact: true })).toHaveCount(
    0,
  );
  const row = page
    .locator(".sealed-plan-row")
    .filter({ hasText: plan.plan_id.slice(0, 8) });
  await row.getByRole("button", { name: "预约并开放只读工作区" }).click();
  await expect(page.getByRole("dialog")).toContainText("关闭页面不会释放预约");
  await page
    .getByRole("button", { name: "确认预约并开放", exact: true })
    .click();
  await row.getByRole("button", { name: "进入封存工作区" }).click();
  await expect(
    page.getByRole("heading", { name: "封存只读工作区" }),
  ).toBeVisible();
  await expect(page.getByLabel("封存查询")).toContainText("封存合成查询 1");
  await expect(page.locator(".sealed-assets img")).toHaveCount(2);
  await expect
    .poll(async () =>
      page
        .locator(".sealed-assets img")
        .evaluateAll((nodes) =>
          nodes.every((node) => (node as HTMLImageElement).naturalWidth > 0),
        ),
    )
    .toBe(true);
  await page
    .locator(".sealed-plans")
    .screenshot({ path: "../../docs/reports/M1-sealed-plans-dark.png" });
  await page.getByRole("button", { name: "切换深浅主题" }).click();
  await page
    .locator(".sealed-plans")
    .screenshot({ path: "../../docs/reports/M1-sealed-plans-light.png" });
  await expect(
    page.getByRole("button", { name: "封存评测执行尚未开放" }),
  ).toBeDisabled();
  const project = await get(`${P}/${plan.plan_id}/annotation-project`);
  const denied = await page.request.get(
    `/api/evaluation/annotation-projects/${project.project_id}/queries`,
    { headers },
  );
  expect(denied.status()).toBe(404);
  await page.reload();
  // Session tokens are deliberately not persisted: reconnect via the launcher URL.
  await page.goto(`/sealed/${plan.plan_id}#token=browser-test-session`);
  await expect(page.getByLabel("封存查询")).toContainText("封存合成查询 1");
  const result = await page.request.post(`${P}/${plan.plan_id}/run`, {
    headers,
    data: {},
  });
  expect(result.status()).toBe(503);
});

test("lost reservation response resumes exactly one sealed project after reload", async ({
  page,
}) => {
  const { plan, get } = await create(page, "sealed-2");
  let dropped = false;
  const keys: string[] = [];
  await page.route(
    `**${P}/${plan.plan_id}/annotation-project`,
    async (route) => {
      if (route.request().method() !== "POST") return route.continue();
      keys.push(route.request().headers()["idempotency-key"]);
      if (!dropped) {
        dropped = true;
        await route.fetch();
        await route.abort("failed");
      } else await route.continue();
    },
  );
  const row = page
    .locator(".sealed-plan-row")
    .filter({ hasText: plan.plan_id.slice(0, 8) });
  await row.getByRole("button", { name: "预约并开放只读工作区" }).click();
  await page
    .getByRole("button", { name: "确认预约并开放", exact: true })
    .click();
  await expect(
    page.getByRole("button", { name: "重试原封存操作" }),
  ).toBeVisible();
  const first = await get(`${P}/${plan.plan_id}`);
  await page.reload();
  await page.goto("/sealed#token=browser-test-session");
  await page.getByRole("button", { name: "重试原封存操作" }).click();
  await expect(
    page.getByRole("status").filter({ hasText: "操作已确认" }),
  ).toBeVisible();
  expect(keys).toHaveLength(2);
  expect(keys[0]).toBe(keys[1]);
  expect((await get(`${P}/${plan.plan_id}`)).project_id).toBe(first.project_id);
  expect(
    await page.evaluate(() => sessionStorage.getItem("pvi.sealed.pending")),
  ).toBeNull();
});

test("another tab opening the same locked plan resumes the same reservation", async ({
  page,
  context,
}) => {
  const { plan, get } = await create(page, "sealed-3");
  const other = await context.newPage();
  await other.goto("/sealed#token=browser-test-session");
  for (const tab of [page, other]) {
    await tab
      .locator(".sealed-plan-row")
      .filter({ hasText: plan.plan_id.slice(0, 8) })
      .getByRole("button", { name: "预约并开放只读工作区" })
      .click();
  }
  await page
    .getByRole("button", { name: "确认预约并开放", exact: true })
    .click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  const first = await get(`${P}/${plan.plan_id}`);
  await other
    .getByRole("button", { name: "确认预约并开放", exact: true })
    .click();
  await expect(
    other.getByRole("status").filter({ hasText: "操作已确认" }),
  ).toBeVisible();
  expect((await get(`${P}/${plan.plan_id}`)).project_id).toBe(first.project_id);
  await other.close();
});
