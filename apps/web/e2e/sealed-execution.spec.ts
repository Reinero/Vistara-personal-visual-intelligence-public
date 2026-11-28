import { test, expect, Page } from "@playwright/test";
test.use({ baseURL: "http://127.0.0.1:8879" });
const headers = { Authorization: "Bearer browser-test-session" };

async function prepare(page: Page, sourceId: string) {
  const get = async (path: string) =>
    (await page.request.get(path, { headers })).json();
  const post = async (path: string, data: object) => {
    const r = await page.request.post(path, {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data,
    });
    expect(r.ok()).toBeTruthy();
    return r.json();
  };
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
  const overview = await get(base + "/collection");
  await post(
    base + `/collection/queries/${overview.queries[0].query_version}/confirm`,
    { expected_confirmation_revision: 0, decision: "CONFIRM" },
  );
  for (const item of (await get(base + "/collection/items")).items)
    await post(base + `/collection/items/${item.item_id}/judgments`, {
      expected_item_revision: 0,
      decision: "GRADE",
      grade: 2,
      preview_kind: "THUMBNAIL",
    });
  await post(base + "/collection/snapshots", {
    expected_annotation_revision: (await get(base + "/collection")).project
      .annotation_revision,
  });
  const url = `/sealed/${plan.plan_id}#token=browser-test-session`;
  await page.goto(url);
  await page.getByRole("button", { name: "进入计划人工采集" }).click();
  return {
    get,
    post,
    base,
    url,
    panel: page.getByRole("region", { name: "封存执行与报告" }),
  };
}

test("sealed execution publishes a synthetic report and requires an audited revision", async ({
  page,
}) => {
  const { panel, get, base } = await prepare(page, "sealed-1");
  const active = (await get("/api/indexes")).active;
  await panel.getByRole("button", { name: "提交封存评测" }).click();
  await expect(panel.getByText(/快照 .*首次执行/)).toBeVisible();
  await panel.getByRole("button", { name: "确认消费并执行" }).click();
  await expect(panel.getByText(/证据不足 · 执行/)).toBeVisible({
    timeout: 15000,
  });
  await expect(panel.getByText(/本批已消费/)).toBeVisible();
  expect((await get("/api/indexes")).active).toEqual(active);
  const first = (await get(base + "/execution")).reports[0];
  const collection = page.getByRole("region", { name: "封存人工采集" });
  await collection
    .getByRole("button", { name: "修正为 0", exact: true })
    .click();
  await expect(
    panel.getByRole("heading", { name: /证据已过期/ }),
  ).toBeVisible();
  await collection.getByRole("button", { name: "冻结封存采集快照" }).click();
  await panel.getByLabel("审计修订原因").fill("合成标签修订验证");
  await panel.getByRole("button", { name: "提交封存评测" }).click();
  await panel.getByRole("button", { name: "确认消费并执行" }).click();
  await expect
    .poll(
      async () =>
        (await get(base + "/execution")).reports.filter(
          (r: { state: string }) => r.state === "SUCCEEDED",
        ).length,
    )
    .toBe(2);
  const after = (await get(base + "/execution")).reports[0];
  expect(after.result).toEqual(first.result);
  expect(after.checksum).toBe(first.checksum);
  await expect(panel.getByText(/同计划审计修订/)).toBeVisible();
  await panel.screenshot({
    path: "../../docs/reports/M1-sealed-execution.png",
  });
});

test("lost execution response reloads and reuses the same consumed execution", async ({
  page,
}) => {
  const { panel, get, base, url } = await prepare(page, "sealed-2");
  let lost = false;
  const keys: string[] = [];
  await page.route(`**${base}/run`, async (route) => {
    keys.push(route.request().headers()["idempotency-key"]);
    if (!lost) {
      lost = true;
      await route.fetch();
      await route.abort("failed");
    } else await route.continue();
  });
  await panel.getByRole("button", { name: "提交封存评测" }).click();
  await panel.getByRole("button", { name: "确认消费并执行" }).click();
  await expect(
    panel.getByRole("button", { name: "重试原执行操作" }),
  ).toBeVisible();
  await page.reload();
  await page.goto(url);
  await page.getByRole("button", { name: "进入计划人工采集" }).click();
  await panel.getByRole("button", { name: "重试原执行操作" }).click();
  await expect(panel.getByText(/证据不足 · 执行/)).toBeVisible();
  expect(keys).toHaveLength(2);
  expect(keys[0]).toBe(keys[1]);
  const outcome = await get(base + "/execution");
  expect(outcome.consumption).toBe("CONSUMED");
  expect(outcome.reports).toHaveLength(1);
});

test("two tabs cannot consume twice and a stale collection cannot promote an expired report", async ({
  page,
  context,
}) => {
  const { panel, get, post, base, url } = await prepare(page, "sealed-3");
  const other = await context.newPage();
  await other.goto(url);
  await other.getByRole("button", { name: "进入计划人工采集" }).click();
  const secondPanel = other.getByRole("region", { name: "封存执行与报告" });
  // Both confirmations capture the same revision before either writes.
  await panel.getByRole("button", { name: "提交封存评测" }).click();
  await secondPanel.getByRole("button", { name: "提交封存评测" }).click();
  await panel.getByRole("button", { name: "确认消费并执行" }).click();
  await expect(panel.getByText(/证据不足 · 执行/)).toBeVisible({
    timeout: 15000,
  });
  const rejected = other.waitForResponse(
    (r) => r.url().endsWith(base + "/run") && r.request().method() === "POST",
  );
  await secondPanel.getByRole("button", { name: "确认消费并执行" }).click();
  expect((await rejected).status()).toBe(409);
  const completed = await get(base + "/execution");
  expect(completed.consumption).toBe("CONSUMED");
  expect(completed.reports).toHaveLength(1);
  expect(
    await other.evaluate(() =>
      sessionStorage.getItem("pvi.sealed.execution.pending"),
    ),
  ).toBeNull();
  await other.reload();
  await other.goto(url);
  await other.getByRole("button", { name: "进入计划人工采集" }).click();
  await expect(secondPanel.getByText(/证据不足 · 执行/)).toBeVisible();
  await expect(
    secondPanel.getByRole("button", { name: "重试原执行操作" }),
  ).toHaveCount(0);

  // Hold the collection at the older CURRENT response while execution polling
  // sees a label correction made elsewhere. Neither response may promote STALE.
  const before = await get(base + "/collection");
  await page.route(`**${base}/collection`, (route) =>
    route.fulfill({ json: before }),
  );
  const item = (await get(base + "/collection/items")).items[0];
  await post(
    base + `/collection/events/${item.current_effective_event_id}/correct`,
    {
      expected_item_revision: item.revision,
      decision: "GRADE",
      grade: 0,
      preview_kind: "THUMBNAIL",
    },
  );
  await expect(panel.getByRole("heading", { name: /证据已过期/ })).toBeVisible({
    timeout: 10000,
  });
  await expect(
    panel.getByText("下列是保留的历史结果，不得作为当前发布依据。"),
  ).toBeVisible();
  const after = (await get(base + "/execution")).reports[0];
  expect(after.result).toEqual(completed.reports[0].result);
  expect(after.checksum).toEqual(completed.reports[0].checksum);
  expect(after.release_gate).toBe("NOT_RUN");
  await other.close();
});

test("an execution outbox can only be resumed from its owning plan", async ({
  page,
}) => {
  const original = await prepare(page, "sealed-4");
  await page.route(`**${original.base}/run`, async (route) => {
    await route.fetch();
    await route.abort("failed");
  });
  await original.panel.getByRole("button", { name: "提交封存评测" }).click();
  await original.panel.getByRole("button", { name: "确认消费并执行" }).click();
  await expect(
    original.panel.getByRole("button", { name: "重试原执行操作" }),
  ).toBeVisible();
  const current = await prepare(page, "sealed-5");
  await expect(current.panel.getByText(/未确认执行属于另一计划/)).toBeVisible();
  await expect(
    current.panel.getByRole("button", { name: "重试原执行操作" }),
  ).toHaveCount(0);
  expect((await current.get(current.base + "/execution")).consumption).toBe(
    "RESERVED",
  );
  await current.panel.getByRole("button", { name: "返回原计划查证" }).click();
  await expect(page).toHaveURL(original.url.split("#")[0]);
  await page.getByRole("button", { name: "进入计划人工采集" }).click();
  await original.panel.getByRole("button", { name: "查证执行操作" }).click();
  await expect(original.panel.getByText("原执行操作已确认")).toBeVisible();
  await expect(
    original.panel.getByRole("button", { name: "重试原执行操作" }),
  ).toHaveCount(0);
});
