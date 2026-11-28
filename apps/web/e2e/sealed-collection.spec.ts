import { test, expect, Page } from "@playwright/test";
test.use({ baseURL: "http://127.0.0.1:8878" });
const headers = { Authorization: "Bearer browser-test-session" };

async function prepare(page: Page, sourceId: string) {
  const get = async (p: string) =>
    (await page.request.get(p, { headers })).json();
  const post = async (p: string, body: object) => {
    const r = await page.request.post(p, {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data: body,
    });
    expect(r.ok()).toBeTruthy();
    return r.json();
  };
  if (!(await get("/api/assets")).items.length) {
    for (const lib of (await get("/api/libraries")).items) {
      const job = await post("/api/libraries/scan", {
        library_id: lib.library_id,
        force_verify: true,
      });
      await expect
        .poll(async () =>
          ["SUCCEEDED", "PARTIAL"].includes(
            (await get(`/api/jobs/${job.job_id}`)).state,
          ),
        )
        .toBe(true);
    }
  }
  const src = (await get("/api/evaluation/retrieval-sources")).items.find(
    (v: { source_id: string }) => v.source_id === sourceId,
  );
  const batch = await post("/api/evaluation/retrieval-batches", {
    source_id: sourceId,
    source_version: src.source_version,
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
  const url = `/sealed/${plan.plan_id}#token=browser-test-session`;
  await page.goto(url);
  await page.getByRole("button", { name: "进入计划人工采集" }).click();
  return {
    base,
    get,
    post,
    url,
    panel: page.getByRole("region", { name: "封存人工采集" }),
  };
}

test("sealed human confirmation grades resume correction retract feedback and immutable snapshot", async ({
  page,
}) => {
  const { panel, base, get, url } = await prepare(page, "sealed-4");
  await expect(
    panel.getByRole("button", { name: "评分 2", exact: true }),
  ).toBeDisabled();
  await panel.getByRole("button", { name: "确认冻结查询语义" }).click();
  await panel.getByRole("button", { name: "评分 2", exact: true }).click();
  await expect(panel.getByText(/图片 1 · 已保存 2 分/)).toBeVisible();
  await panel.getByRole("button", { name: "下一张", exact: true }).click();
  await expect(panel.getByText(/图片 2 · 未判断/)).toBeVisible();
  await page.reload();
  await page.goto(url);
  await page.getByRole("button", { name: "进入计划人工采集" }).click();
  await expect(panel.getByText(/图片 2 · 未判断/)).toBeVisible();
  await page.reload();
  await page.goto(url);
  await page.getByRole("button", { name: "进入计划人工采集" }).click();
  await expect(panel.getByText(/图片 2 · 未判断/)).toBeVisible();
  await panel.getByRole("button", { name: "评分 1", exact: true }).click();
  await expect(
    panel.getByRole("button", { name: "冻结封存采集快照" }),
  ).toBeEnabled();
  await panel.getByRole("button", { name: "冻结封存采集快照" }).click();
  await expect(panel.getByText(/当前证据/)).toBeVisible();
  const snapshot = (await get(base + "/collection")).snapshots[0];
  await panel.getByRole("button", { name: "修正为 0", exact: true }).click();
  await expect(panel.getByText(/证据已过期/)).toBeVisible();
  await panel
    .getByRole("button", { name: "撤销当前判断", exact: true })
    .click();
  await expect(panel.getByText(/图片 2 · 已保存 1 分/)).toBeVisible();
  await panel.getByRole("button", { name: "查看判断历史" }).click();
  await expect(panel.getByRole("list", { name: "判断历史" })).toContainText(
    "撤销",
  );
  await panel.getByRole("button", { name: "反馈当前项问题" }).click();
  await panel.getByLabel("问题说明").fill("合成反馈，不影响语义");
  await panel.getByRole("button", { name: "提交采集反馈" }).click();
  await panel.getByRole("button", { name: "处理问题", exact: true }).click();
  await panel.getByLabel("处理说明").fill("已核验");
  await panel.getByRole("button", { name: "保存处理" }).click();
  await expect(panel.getByText(/已解决/)).toBeVisible();
  const current = await get(
    `${base}/collection/snapshots/${snapshot.snapshot_id}`,
  );
  expect(current.checksum).toBe(snapshot.checksum);
  expect(current.validity).toBe("STALE");
  await panel.screenshot({
    path: "../../docs/reports/M1-sealed-collection.png",
  });
  const result = await page.request.post(base + "/run", { headers, data: {} });
  expect(result.status()).toBe(503);
});

test("lost sealed grade response reloads and retries once without changing its target", async ({
  page,
}) => {
  const { panel, base, get, url } = await prepare(page, "sealed-5");
  await panel.getByRole("button", { name: "确认冻结查询语义" }).click();
  let lost = false;
  const keys: string[] = [];
  await page.route(`**${base}/collection/items/*/judgments`, async (route) => {
    keys.push(route.request().headers()["idempotency-key"]);
    if (!lost) {
      lost = true;
      await route.fetch();
      await route.abort("failed");
    } else await route.continue();
  });
  await panel.getByRole("button", { name: "评分 2", exact: true }).click();
  await expect(
    panel.getByRole("button", { name: "重试原采集操作" }),
  ).toBeVisible();
  await page.reload();
  await page.goto(url);
  await page.getByRole("button", { name: "进入计划人工采集" }).click();
  await panel.getByRole("button", { name: "重试原采集操作" }).click();
  await expect(panel.getByText(/图片 1 · 已保存 2 分/)).toBeVisible();
  expect(keys).toHaveLength(2);
  expect(keys[0]).toBe(keys[1]);
  const items = (await get(base + "/collection/items")).items;
  expect(items[0].revision).toBe(1);
  expect(items[1].revision).toBe(0);
});

test("unsent feedback recovers with original text without storing the secret draft", async ({
  page,
}) => {
  const { panel, base, get, url } = await prepare(page, "sealed-6");
  await panel.getByRole("button", { name: "确认冻结查询语义" }).click();
  let dropped = false;
  const keys: string[] = [];
  await page.route(`**${base}/collection/issues`, async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    keys.push(route.request().headers()["idempotency-key"]);
    if (!dropped) {
      dropped = true;
      await route.abort("failed");
    } else await route.continue();
  });
  const secret = "仅保留内存的封存反馈文字";
  await panel.getByRole("button", { name: "反馈当前项问题" }).click();
  await panel.getByLabel("问题说明").fill(secret);
  await panel.getByRole("button", { name: "提交采集反馈" }).click();
  await expect(
    panel.getByRole("button", { name: "重试原采集操作" }),
  ).toBeVisible();
  expect(
    await page.evaluate(() => JSON.stringify(sessionStorage)),
  ).not.toContain(secret);
  await page.reload();
  await page.goto(url);
  await page.getByRole("button", { name: "进入计划人工采集" }).click();
  await panel.getByLabel("重新填写原说明（不会持久保存）").fill(secret);
  await panel.getByRole("button", { name: "重试原采集操作" }).click();
  await expect(
    panel.getByText(`其他 · 待处理 · ${secret}`, { exact: true }),
  ).toBeVisible();
  expect(keys).toHaveLength(2);
  expect(keys[0]).toBe(keys[1]);
  expect((await get(base + "/collection")).issues).toHaveLength(1);
  expect(
    await page.evaluate(() => JSON.stringify(sessionStorage)),
  ).not.toContain(secret);
});

test("copied collection tabs have independent position writers and reload anchors", async ({
  page,
  context,
}) => {
  const { panel, get, base, url } = await prepare(page, "sealed-7");
  await panel.getByRole("button", { name: "确认冻结查询语义" }).click();
  await expect(
    panel.getByRole("button", { name: "撤销查询确认" }),
  ).toBeEnabled();
  const firstSession = await page.evaluate(() =>
    sessionStorage.getItem("pvi.sealed.collection.view"),
  );
  const stored = await page.evaluate(() =>
    Object.fromEntries(Object.entries(sessionStorage)),
  );
  const other = await context.newPage();
  await other.addInitScript((values) => {
    for (const [key, value] of Object.entries(values))
      sessionStorage.setItem(key, value);
  }, stored);
  await other.goto(url);
  await other.getByRole("button", { name: "进入计划人工采集" }).click();
  const secondPanel = other.getByRole("region", { name: "封存人工采集" });
  await expect(
    secondPanel.getByRole("button", { name: "撤销查询确认" }),
  ).toBeEnabled();
  const secondSession = await other.evaluate(() =>
    sessionStorage.getItem("pvi.sealed.collection.view"),
  );
  expect(secondSession).not.toBe(firstSession);
  await panel.getByRole("button", { name: "下一张", exact: true }).click();
  await expect(panel.getByText(/图片 2 · 未判断/)).toBeVisible();
  const first = await get(
    `${base}/collection/position?view_session_id=${firstSession}`,
  );
  const second = await get(
    `${base}/collection/position?view_session_id=${secondSession}`,
  );
  expect(first.item_id).not.toBe(second.item_id);
  // Avoid reinjecting the original copied storage on the reload under test.
  await other.close();
});
