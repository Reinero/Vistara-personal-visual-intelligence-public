import { test, expect, Page } from "@playwright/test";

const headers = { Authorization: "Bearer browser-test-session" };
async function project(page: Page, name: string) {
  const libs = await (
    await page.request.get("/api/libraries", { headers })
  ).json();
  const created = await (
    await page.request.post("/api/evaluation/annotation-projects", {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data: {
        name,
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
      data: { text: "审查颜色", intent_id: "color" },
    })
  ).json();
  await page.request.post(base + `/queries/${q.query_version}/review`, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data: { expected_query_revision: 1, decision: "ACCEPT" },
  });
  const url = `/annotations/${created.project_id}#token=browser-test-session`;
  await page.goto(url);
  await expect(
    page.getByRole("button", { name: "2 · 明确相关", exact: true }),
  ).toBeEnabled();
  return { base, url, q };
}

test("acknowledged lost issue response must not reuse the previous issue identity", async ({
  page,
}) => {
  const { base } = await project(page, "反馈恢复审查");
  let drop = true;
  await page.route("**/annotation-projects/*/issues", async (route) => {
    if (route.request().method() === "POST" && drop) {
      drop = false;
      await route.fetch();
      await route.abort("failed");
    } else await route.continue();
  });
  await page.getByRole("button", { name: "报告问题", exact: true }).click();
  await page
    .getByLabel("问题说明", { exact: true })
    .fill("第一条已保存但响应丢失");
  await page.getByRole("button", { name: "保存问题", exact: true }).click();
  await page.getByRole("button", { name: "查证保存结果", exact: true }).click();
  await expect(page.getByText("已查证保存结果", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "报告问题", exact: true }).click();
  await page.getByLabel("问题说明", { exact: true }).fill("第二条独立问题");
  await page.getByRole("button", { name: "保存问题", exact: true }).click();
  await expect
    .poll(
      async () =>
        (await (await page.request.get(base + "/issues", { headers })).json())
          .items.length,
    )
    .toBe(2);
});

test("cloned tab positions are independent and reload resumes its own item", async ({
  page,
  context,
}) => {
  const { base, url } = await project(page, "多标签页续标");
  await page.getByRole("button", { name: /图片 2 ·/ }).click();
  await expect(
    page.getByRole("img", { name: "标注图片 2", exact: true }),
  ).toBeVisible();
  const firstSession = await page.evaluate(() =>
    sessionStorage.getItem("pvi.annotation.view"),
  );
  const firstPosition = await (
    await page.request.get(base + `/position?view_session_id=${firstSession}`, {
      headers,
    })
  ).json();
  const clone = await context.newPage();
  await clone.addInitScript(
    (value) => sessionStorage.setItem("pvi.annotation.view", value!),
    firstSession,
  );
  await clone.goto(url);
  await expect(
    clone.getByRole("img", { name: "标注图片 2", exact: true }),
  ).toBeVisible();
  await clone.getByRole("button", { name: /图片 1 ·/ }).click();
  await expect(
    clone.getByRole("img", { name: "标注图片 1", exact: true }),
  ).toBeVisible();
  const after = await (
    await page.request.get(base + `/position?view_session_id=${firstSession}`, {
      headers,
    })
  ).json();
  expect(after.item_id).toBe(firstPosition.item_id);
  await page.reload();
  await page.goto(url);
  await expect(
    page.getByRole("img", { name: "标注图片 2", exact: true }),
  ).toBeVisible();
  await page.goto("/library");
  await page.reload();
  await page.goto(url);
  await expect(
    page.getByRole("img", { name: "标注图片 2", exact: true }),
  ).toBeVisible();
});

test("feedback retains its original item through focus refresh and resume changes", async ({
  page,
}) => {
  const { base, q } = await project(page, "反馈上下文冻结");
  const original = (
    await (
      await page.request.get(base + "/items?query_version=" + q.query_version, {
        headers,
      })
    ).json()
  ).items[0];
  const second = await (
    await page.request.post(base + "/queries", {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data: { text: "第二条查询", intent_id: "second" },
    })
  ).json();
  await page.request.post(base + `/queries/${second.query_version}/review`, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data: { expected_query_revision: 1, decision: "ACCEPT" },
  });
  await page.getByRole("button", { name: "报告问题", exact: true }).click();
  await page
    .getByLabel("问题说明", { exact: true })
    .fill("仅针对最初图片的疑问");
  await page.getByLabel("同时跳过当前未判断项").check();
  const other = (
    await (
      await page.request.get(
        base + "/items?query_version=" + second.query_version,
        { headers },
      )
    ).json()
  ).items[1];
  const session = await page.evaluate(() =>
    sessionStorage.getItem("pvi.annotation.view"),
  );
  const position = await (
    await page.request.get(base + `/position?view_session_id=${session}`, {
      headers,
    })
  ).json();
  await page.request.post(base + "/position", {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data: {
      view_session_id: session,
      item_id: other.item_id,
      expected_position_revision: position?.revision || 0,
    },
  });
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(page.getByLabel("当前标注查询")).toHaveValue(
    second.query_version,
  );
  await page.getByRole("button", { name: "保存问题", exact: true }).click();
  await expect
    .poll(
      async () =>
        (await (await page.request.get(base + "/issues", { headers })).json())
          .items.length,
    )
    .toBe(1);
  const issue = (
    await (await page.request.get(base + "/issues", { headers })).json()
  ).items[0];
  expect(issue.query_version).toBe(q.query_version);
  expect(issue.item_id).toBe(original.item_id);
  expect(
    (
      await (
        await page.request.get(base + "/items/" + original.item_id, { headers })
      ).json()
    ).state,
  ).toBe("SKIPPED");
  expect(
    (
      await (
        await page.request.get(base + "/items/" + other.item_id, { headers })
      ).json()
    ).state,
  ).toBe("UNJUDGED");
});

test("query navigation locks scoring until the new item and position are ready", async ({
  page,
}) => {
  const { base } = await project(page, "切题中禁止旧题评分");
  const second = await (
    await page.request.post(base + "/queries", {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data: { text: "延迟查询", intent_id: "slow" },
    })
  ).json();
  await page.request.post(base + `/queries/${second.query_version}/review`, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data: { expected_query_revision: 1, decision: "ACCEPT" },
  });
  await expect(
    page.getByLabel("当前标注查询").locator("option", { hasText: "延迟查询" }),
  ).toHaveCount(1);
  let release!: () => void;
  const gate = new Promise<void>((r) => {
    release = r;
  });
  await page.route("**/items?*", async (route) => {
    if (
      new URL(route.request().url()).searchParams.get("query_version") ===
      second.query_version
    )
      await gate;
    await route.continue();
  });
  await page.getByLabel("当前标注查询").selectOption(second.query_version);
  await expect(
    page.getByRole("button", { name: "2 · 明确相关", exact: true }),
  ).toBeDisabled();
  release();
  await expect(
    page.getByRole("button", { name: "2 · 明确相关", exact: true }),
  ).toBeEnabled();
});

test("stale tab grading cannot overwrite a newer judgment and explicit correction still works", async ({
  page,
  context,
}) => {
  const { base, url } = await project(page, "跨标签页评分冲突");
  await page.getByLabel("保存后前往下一项").uncheck();
  const other = await context.newPage();
  await other.goto(url);
  await other.getByLabel("保存后前往下一项").uncheck();
  await expect(
    other.getByRole("button", { name: "1 · 部分相关", exact: true }),
  ).toBeEnabled();
  let release!: () => void, reached!: () => void;
  const gate = new Promise<void>((r) => {
      release = r;
    }),
    started = new Promise<void>((r) => {
      reached = r;
    });
  await page.route("**/items/*/judgments", async (route) => {
    reached();
    await gate;
    await route.continue();
  });
  await page.getByRole("button", { name: "2 · 明确相关", exact: true }).click();
  await started;
  await other
    .getByRole("button", { name: "1 · 部分相关", exact: true })
    .click();
  await expect(other.getByText(/当前：已评分 1/)).toBeVisible();
  release();
  await expect(
    page.getByRole("alert").filter({ hasText: "ANNOTATION_REVISION_CONFLICT" }),
  ).toBeVisible();
  await expect(page.getByText(/当前：已评分 1/)).toBeVisible();
  const items = (
    await (await page.request.get(base + "/items", { headers })).json()
  ).items;
  const item = items.find((i: { grade: number | null }) => i.grade === 1);
  expect(
    (
      await (
        await page.request.get(base + `/items/${item.item_id}/history`, {
          headers,
        })
      ).json()
    ).items,
  ).toHaveLength(1);
  await page.getByRole("button", { name: "2 · 明确相关", exact: true }).click();
  await expect(page.getByText(/当前：已评分 2/)).toBeVisible();
  expect(
    (
      await (
        await page.request.get(base + `/items/${item.item_id}/history`, {
          headers,
        })
      ).json()
    ).items,
  ).toHaveLength(2);
});

test("reviewing another query preserves the unsaved query editor", async ({
  page,
}) => {
  await project(page, "审核不清空草稿");
  await page.getByLabel("查询描述").fill("尚未提交的另一查询");
  await page.getByRole("button", { name: "接受查询", exact: true }).click();
  await expect(page.getByLabel("查询描述")).toHaveValue("尚未提交的另一查询");
});
