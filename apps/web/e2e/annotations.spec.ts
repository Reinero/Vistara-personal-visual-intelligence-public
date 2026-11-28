import { test, expect } from "@playwright/test";

test("formal annotation prepares, reviews, saves, resumes, corrects, retracts and tracks feedback", async ({
  page,
}) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.goto("/#token=browser-test-session");
  await page.getByRole("button", { name: "标注与评测", exact: true }).click();
  await page.getByLabel("标注项目名称").fill("浏览器标注闭环");
  await page.getByLabel("标注图库").selectOption({ label: "测试图片库" });
  await page.getByLabel("标注图片数量").fill("2");
  await page.getByRole("button", { name: "准备项目", exact: true }).click();
  await expect(page).toHaveURL(/annotations\/.+/);
  const projectUrl = page.url();
  await expect(page.getByLabel("查询描述")).toBeVisible();
  await page.getByLabel("查询描述").fill("蓝色为主的画面");
  await page.getByRole("button", { name: "添加查询", exact: true }).click();
  await page.getByRole("button", { name: "接受查询", exact: true }).click();
  await page.getByRole("button", { name: "确认方案并开始正式标注" }).click();
  await page
    .getByLabel("当前标注查询")
    .selectOption({ label: "蓝色为主的画面 · 已接受" });
  await page.getByLabel("保存后前往下一项").uncheck();
  const grade = page.getByRole("button", { name: "2 · 明确相关", exact: true });
  await expect(grade).toBeEnabled();
  await grade.click();
  await expect(page.getByText(/当前：已评分 2/)).toBeVisible();
  await page.getByRole("button", { name: "0 · 不相关", exact: true }).click();
  await expect(page.getByText(/当前：已评分 0/)).toBeVisible();
  await page.getByRole("button", { name: "撤销上一条", exact: true }).click();
  await expect(page.getByText(/当前：已评分 2/)).toBeVisible();
  await page.reload();
  // The session token deliberately does not survive a reload; reconnect with the launcher link.
  await expect(
    page.getByRole("heading", { name: "连接本地工作台" }),
  ).toBeVisible();
  await page.goto(projectUrl + "#token=browser-test-session");
  await expect(page.getByText(/当前：已评分 2/)).toBeVisible();
  await page.getByRole("button", { name: "报告问题", exact: true }).click();
  await page
    .getByLabel("问题说明", { exact: true })
    .fill("描述中的蓝色需要明确范围");
  await page.getByRole("button", { name: "保存问题", exact: true }).click();
  await page.getByText("问题反馈（1）", { exact: true }).click();
  await expect(
    page.getByText("描述中的蓝色需要明确范围", { exact: true }),
  ).toBeVisible();
  await page
    .getByLabel("处理说明 描述中的蓝色需要明确范围")
    .fill("确认以整个画面的主色判断");
  await page.getByRole("button", { name: "解决", exact: true }).click();
  await expect(page.getByText(/已解决 ·/)).toBeVisible();
  await page.getByLabel("处理说明 描述中的蓝色需要明确范围").fill("重新复核");
  await page.getByRole("button", { name: "重开", exact: true }).click();
  await expect(page.getByText(/待处理 ·/)).toBeVisible();
  await page.getByRole("button", { name: "处理历史", exact: true }).click();
  await expect(page.getByText(/解决 · 确认以整个画面的主色判断/)).toBeVisible();
  await expect(page.getByText(/重开 · 重新复核/)).toBeVisible();

  await page.getByRole("button", { name: "查看本项历史", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "撤销此有效判断" }),
  ).toBeVisible();
  expect(errors).toEqual([]);
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({
    path: "../../docs/reports/M1-annotation-workbench.png",
    fullPage: true,
  });
  await page.getByRole("button", { name: "切换深浅主题" }).click();
  await page.setViewportSize({ width: 760, height: 900 });
  expect(
    await page.evaluate(
      () =>
        document.documentElement.scrollWidth <=
        document.documentElement.clientWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: "../../docs/reports/M1-annotation-workbench-light-narrow.png",
    fullPage: true,
  });
});

test("double click and held scoring key cannot grade the following image", async ({
  page,
}) => {
  const headers = { Authorization: "Bearer browser-test-session" };
  const libs = await (
    await page.request.get("/api/libraries", { headers })
  ).json();
  const created = await (
    await page.request.post("/api/evaluation/annotation-projects", {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data: {
        name: "防连击",
        source: { library_ids: [libs.items[0].library_id], count: 2 },
      },
    })
  ).json();
  const base = `/api/evaluation/annotation-projects/${created.project_id}`;
  await expect
    .poll(
      async () =>
        (await (await page.request.get(base, { headers })).json()).state,
    )
    .toBe("DRAFT");
  const q = await (
    await page.request.post(base + "/queries", {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data: { text: "颜色", intent_id: "color" },
    })
  ).json();
  await page.request.post(base + `/queries/${q.query_version}/review`, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data: { expected_query_revision: 1, decision: "ACCEPT" },
  });
  await page.goto(
    `/annotations/${created.project_id}#token=browser-test-session`,
  );
  const score = page.getByRole("button", { name: "2 · 明确相关", exact: true });
  await expect(score).toBeEnabled();
  await score.dblclick();
  await expect
    .poll(
      async () =>
        (await (await page.request.get(base, { headers })).json()).progress
          .graded,
    )
    .toBe(1);
  await expect(page.getByText(/当前：未判断/)).toBeVisible();
  await expect(score).toBeEnabled();
  await page.keyboard.down("2");
  await expect
    .poll(
      async () =>
        (await (await page.request.get(base, { headers })).json()).progress
          .graded,
    )
    .toBe(2);
  await page.keyboard.down("2");
  await page.keyboard.up("2");
  const items = await (
    await page.request.get(base + "/items", { headers })
  ).json();
  for (const item of items.items) {
    const history = await (
      await page.request.get(base + `/items/${item.item_id}/history`, {
        headers,
      })
    ).json();
    expect(history.items).toHaveLength(1);
  }
});

test("lost response is resolved without duplicate annotation", async ({
  page,
}) => {
  const headers = { Authorization: "Bearer browser-test-session" };
  const libraries = await (
    await page.request.get("/api/libraries", { headers })
  ).json();
  const create = await page.request.post(
    "/api/evaluation/annotation-projects",
    {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data: {
        name: "恢复测试",
        source: { library_ids: [libraries.items[0].library_id], count: 1 },
      },
    },
  );
  const pid = (await create.json()).project_id,
    base = `/api/evaluation/annotation-projects/${pid}`;
  await expect
    .poll(
      async () =>
        (await (await page.request.get(base, { headers })).json()).state,
    )
    .toBe("DRAFT");
  const q = await (
    await page.request.post(base + "/queries", {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data: {
        text: "画面颜色",
        intent_id: "color",
        language: "zh",
        category: "COLOR",
      },
    })
  ).json();
  await page.request.post(base + `/queries/${q.query_version}/review`, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data: { expected_query_revision: 1, decision: "ACCEPT" },
  });
  await page.goto(`/annotations/${pid}#token=browser-test-session`);
  let intercepted = false;
  await page.route("**/items/*/judgments", async (route) => {
    if (!intercepted) {
      intercepted = true;
      await route.fetch();
      await route.abort("failed");
    } else await route.continue();
  });
  await expect(
    page.getByRole("button", { name: "2 · 明确相关", exact: true }),
  ).toBeEnabled();
  await page.getByRole("button", { name: "2 · 明确相关", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "查证保存结果", exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "查证保存结果", exact: true }).click();
  await expect(page.getByText(/当前：已评分 2/)).toBeVisible();
  const items = await (
    await page.request.get(base + "/items", { headers })
  ).json();
  const history = await (
    await page.request.get(base + `/items/${items.items[0].item_id}/history`, {
      headers,
    })
  ).json();
  expect(history.items).toHaveLength(1);
});
