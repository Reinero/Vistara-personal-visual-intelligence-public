import { test, expect } from "@playwright/test";

test.use({ baseURL: "http://127.0.0.1:8878" });
test("group review, immutable snapshot, fixed rankings and development report", async ({
  page,
}) => {
  const headers = { Authorization: "Bearer browser-test-session" };
  const post = async (path: string, data: object) => {
    const result = await page.request.post(path, {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data,
    });
    expect(result.ok()).toBeTruthy();
    return result.json();
  };
  const created = await post("/api/evaluation/annotation-projects", {
    name: "B 闭环验证",
    source: { template_id: "synthetic-b", template_version: "1" },
  });
  const base = `/api/evaluation/annotation-projects/${created.project_id}`;
  const get = async (path: string) =>
    (await page.request.get(path, { headers })).json();
  await expect.poll(async () => (await get(base)).state).toBe("DRAFT");
  const q = (await get(base + "/queries")).items[0];
  await post(base + `/queries/${q.query_version}/review`, {
    expected_query_revision: 1,
    decision: "ACCEPT",
  });
  for (const item of (await get(base + "/items")).items)
    await post(base + `/items/${item.item_id}/judgments`, {
      expected_item_revision: 0,
      decision: "GRADE",
      grade: 2,
      preview_kind: "THUMBNAIL",
    });
  const project = await get(base);
  await post(base + "/activate", {
    expected_revision: project.revision,
    pool_hash: project.pool_hash,
    query_set_hash: project.query_set_hash,
    protocol_version: project.protocol_version,
  });
  const active = (await get("/api/indexes")).active;
  await page.goto(
    `/annotations/${created.project_id}#token=browser-test-session`,
  );
  const panel = page.locator(".annotation-workbench");
  await expect(
    panel.getByRole("button", { name: "不同图", exact: true }),
  ).toBeVisible();
  await panel.getByRole("button", { name: "不同图", exact: true }).click();
  const groups = (await get(base + "/clusters")).items;
  for (const group of groups) {
    await panel.getByLabel("当前复核分组").selectOption(group.group_id);
    await panel
      .getByRole("button", { name: "确认此图已检查", exact: true })
      .click();
    await expect(
      panel.getByRole("button", { name: "撤销此图检查", exact: true }),
    ).toBeVisible();
  }
  await panel
    .getByRole("button", { name: "确认全部分组复核", exact: true })
    .click();
  await expect(
    panel.getByRole("status").filter({ hasText: "完整分组复核已确认" }),
  ).toBeVisible();
  await panel
    .getByRole("button", { name: "冻结开发快照", exact: true })
    .click();
  await expect(panel.getByLabel("评测快照").locator("option")).toHaveCount(2);
  await panel.getByRole("checkbox", { name: /候选 / }).first().check();
  await panel
    .getByRole("button", { name: "生成固定候选排名", exact: true })
    .click();
  await expect(
    panel.getByRole("button", { name: "生成开发报告", exact: true }),
  ).toBeEnabled({ timeout: 15000 });
  await panel
    .getByRole("button", { name: "生成开发报告", exact: true })
    .click();
  await expect(
    panel.getByRole("cell", { name: "nDCG", exact: true }),
  ).toBeVisible({ timeout: 15000 });
  expect((await get("/api/indexes")).active).toEqual(active);
  const revisionsBefore = (await get(base + "/items")).items.map(
    (i: { revision: number }) => i.revision,
  );
  await panel
    .getByRole("button", { name: "冻结开发快照", exact: true })
    .focus();
  await page.keyboard.press("0");
  expect(
    (await get(base + "/items")).items.map(
      (i: { revision: number }) => i.revision,
    ),
  ).toEqual(revisionsBefore);
  const report = (await get(base + "/reports")).items[0];
  expect(report.release_gate).toBe("NOT_RUN");
  await panel.screenshot({
    path: "../../docs/reports/M1-annotation-workbench-B.png",
  });
  const item = (await get(base + "/items")).items[0];
  await post(base + `/events/${item.current_effective_event_id}/correct`, {
    expected_item_revision: item.revision,
    decision: "GRADE",
    grade: 0,
    preview_kind: "THUMBNAIL",
  });
  await expect(
    panel.getByRole("heading", { name: /证据已过期/ }),
  ).toBeVisible();
  const stale = await get(base + `/reports/${report.report_id}`);
  expect(stale.result).toEqual(report.result);
  expect(stale.checksum).toBe(report.checksum);
  const sealed = await page.request.post(
    "/api/evaluation/annotation-projects",
    {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data: {
        name: "禁止封存",
        purpose: "TEST",
        source: { template_id: "synthetic-b", template_version: "1" },
      },
    },
  );
  expect(sealed.status()).toBe(503);
});

test("group merge split move and stale preview rejection use real UI", async ({
  page,
}) => {
  const headers = { Authorization: "Bearer browser-test-session" };
  const post = async (path: string, data: object) => {
    const r = await page.request.post(path, {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data,
    });
    expect(r.ok()).toBeTruthy();
    return r.json();
  };
  const project = await post("/api/evaluation/annotation-projects", {
    name: "分组操作验证",
    source: { template_id: "synthetic-b", template_version: "1" },
  });
  const base = `/api/evaluation/annotation-projects/${project.project_id}`;
  const get = async (path: string) =>
    (await page.request.get(path, { headers })).json();
  await expect.poll(async () => (await get(base)).state).toBe("DRAFT");
  await page.goto(
    `/annotations/${project.project_id}#token=browser-test-session`,
  );
  const panel = page.locator(".annotation-workbench");
  await panel
    .getByRole("button", { name: "同一画面变体", exact: true })
    .click();
  await panel.getByText("选择多个完整组进行合并", { exact: true }).click();
  await panel.getByRole("button", { name: "预览合并", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "确认分组变更" });
  await expect(dialog.getByText(/共 2 张图片/)).toBeVisible();
  await dialog
    .getByRole("button", { name: "确认分组变更", exact: true })
    .click();
  await expect(dialog).toBeHidden();
  await expect(panel.getByLabel("当前复核分组").locator("option")).toHaveCount(
    1,
  );
  await panel.getByLabel("选择用于分组操作", { exact: true }).first().check();
  await panel
    .getByRole("button", { name: "将选中图片拆为一组", exact: true })
    .click();
  await dialog
    .getByRole("button", { name: "确认分组变更", exact: true })
    .click();
  await expect(panel.getByLabel("当前复核分组").locator("option")).toHaveCount(
    2,
  );
  const groups = (await get(base + "/clusters")).items;
  await panel.getByLabel("当前复核分组").selectOption(groups[0].group_id);
  await panel.getByLabel("选择用于分组操作", { exact: true }).check();
  await panel.getByLabel("移动目标组").selectOption(groups[1].group_id);
  await panel.getByRole("button", { name: "预览移动", exact: true }).click();
  await dialog
    .getByRole("button", { name: "确认分组变更", exact: true })
    .click();
  await expect(panel.getByLabel("当前复核分组").locator("option")).toHaveCount(
    1,
  );
  await panel.getByLabel("选择用于分组操作", { exact: true }).first().check();
  await panel
    .getByRole("button", { name: "将选中图片拆为一组", exact: true })
    .click();
  const before = await get(base + "/clusters");
  const asset = before.items[0].members[0];
  await post(base + `/assets/${asset.asset_id}/review`, {
    expected_review_revision: asset.review_revision,
    reviewed: true,
  });
  await dialog
    .getByRole("button", { name: "确认分组变更", exact: true })
    .click();
  await expect(
    page.getByRole("alert").filter({ hasText: "ANNOTATION_REVISION_CONFLICT" }),
  ).toBeVisible();
  expect((await get(base + "/clusters")).items).toHaveLength(1);
  await dialog.getByRole("button", { name: "取消变更", exact: true }).click();
  await expect(dialog).toBeHidden();
  await panel
    .getByRole("button", { name: /放大复核图片/ })
    .first()
    .click();
  const imageDialog = page.getByRole("dialog", { name: "查看复核图片" });
  await expect(imageDialog).toBeVisible();
  const lib = (await get("/api/libraries")).items[0];
  await post(`/api/libraries/${lib.library_id}/disable`, {
    expected_revision: lib.revision,
  });
  try {
    await expect(imageDialog).toBeHidden({ timeout: 10000 });
    await expect(panel.locator("img")).toHaveCount(0);
  } finally {
    const disabled = (await get("/api/libraries")).items[0];
    await post(`/api/libraries/${lib.library_id}/enable`, {
      expected_revision: disabled.revision,
    });
  }
});
