import { test, expect, type Page } from "@playwright/test";
const base = "http://127.0.0.1:8882";
const headers = { Authorization: "Bearer browser-test-session" };
const box = "pvi.organization-batch.pending";
function panel(page: Page) {
  return page.getByRole("region", { name: "批量收藏与备注", exact: true });
}
async function fixture(page: Page, paused: boolean) {
  const response = await page.request.post(base + "/api/__fixture/control", {
    headers,
    data: { paused },
  });
  expect(response.ok()).toBeTruthy();
}
async function begin(page: Page, count = 1) {
  await page.goto(base + "/browse#token=browser-test-session");
  await expect(page.locator(".browse-card")).toHaveCount(30);
  const ids: string[] = [];
  for (let i = 0; i < count; i++) {
    ids.push(
      (await page
        .locator(".browse-card")
        .nth(i)
        .getAttribute("data-browse-asset"))!,
    );
    await page.locator(".browse-entry > label input").nth(i).check();
  }
  await page.getByRole("button", { name: "冻结所选范围", exact: true }).click();
  await expect(
    page.getByText(new RegExp(`已冻结.*固定 ${count} 张图片`)),
  ).toBeVisible();
  const selection = page.url().split("/").pop()!;
  await page
    .getByRole("button", { name: "批量收藏与备注", exact: true })
    .click();
  await expect(
    panel(page).getByRole("heading", { name: "确认固定范围与动作" }),
  ).toBeVisible();
  return { ids, selection };
}
async function submit(page: Page, choice = "FAVORITE", note = "") {
  await panel(page)
    .getByLabel("批量动作", { exact: true })
    .selectOption(choice);
  if (choice === "NOTE")
    await panel(page).getByLabel("统一备注", { exact: true }).fill(note);
  await panel(page)
    .getByRole("checkbox", { name: /我已确认对固定/ })
    .check();
  await panel(page)
    .getByRole("button", { name: "提交批量整理", exact: true })
    .click();
}
async function summary(page: Page) {
  const response = await page.request.get(
    base + "/api/organization-batches/" + page.url().split("/").pop(),
    { headers },
  );
  expect(response.ok()).toBeTruthy();
  return response.json();
}
async function done(page: Page, phase = "APPLY") {
  await expect(page).toHaveURL(/\/organization-batches\/(?!new\/)[^/]+$/);
  await expect
    .poll(async () => {
      const b = await summary(page);
      return `${b.phase}:${b.state}`;
    })
    .toBe(`${phase}:SUCCEEDED`);
  await panel(page)
    .getByRole("button", { name: "刷新批次状态", exact: true })
    .click();
  await expect(panel(page).getByText(/原范围.*处理完成/)).toBeVisible();
}
async function facts(page: Page, id: string) {
  return (
    await page.request.get(base + `/api/assets/${id}/organization`, { headers })
  ).json();
}

test("B2.2 formal favorite flow preserves notes, one-time usage, reload and append-only undo", async ({
  page,
}) => {
  const { ids, selection } = await begin(page, 2);
  const before = await Promise.all(ids.map((id) => facts(page, id)));
  await submit(page);
  await done(page);
  for (let i = 0; i < ids.length; i++)
    expect(await facts(page, ids[i])).toMatchObject({
      favorite: true,
      note: before[i].note,
    });
  const url = page.url();
  await page.reload();
  await page.goto(url + "#token=browser-test-session");
  await expect(panel(page).getByText(/原范围.*处理完成/)).toBeVisible();
  await panel(page)
    .getByRole("checkbox", { name: /确认撤销原批最多/ })
    .check();
  await panel(page)
    .getByRole("button", { name: "开始撤销此批次", exact: true })
    .click();
  await done(page, "UNDO");
  for (let i = 0; i < ids.length; i++)
    expect(await facts(page, ids[i])).toMatchObject({
      favorite: before[i].favorite,
      note: before[i].note,
    });
  const frozen = await (
    await page.request.get(base + `/api/asset-selections/${selection}`, {
      headers,
    })
  ).json();
  expect(frozen.usage.owner).toBe("assets.organization");
  expect(frozen.available_actions.execute.allowed).toBe(false);
  expect(frozen.available_actions.cancel.allowed).toBe(false);
  expect(await panel(page).locator("img").count()).toBe(0);
});

test("B2.2 note confirmation resets on edits, uses code points and keeps sensitive text out of persisted recovery", async ({
  page,
}) => {
  const { ids } = await begin(page);
  const secret = "只保存在服务端的批量备注😀";
  await panel(page)
    .getByLabel("批量动作", { exact: true })
    .selectOption("NOTE");
  await panel(page)
    .getByLabel("统一备注", { exact: true })
    .fill("😀".repeat(4001));
  await expect(
    panel(page).getByText("备注超过4000个字符", { exact: false }),
  ).toBeVisible();
  await panel(page)
    .getByLabel("统一备注", { exact: true })
    .fill("😀".repeat(4000));
  await panel(page)
    .getByRole("checkbox", { name: /我已确认对固定/ })
    .check();
  await expect(
    panel(page).getByRole("button", { name: "提交批量整理", exact: true }),
  ).toBeEnabled();
  await panel(page).getByLabel("统一备注", { exact: true }).fill(secret);
  await expect(
    panel(page).getByRole("button", { name: "提交批量整理", exact: true }),
  ).toBeDisabled();
  await page.route("**/api/organization-batches", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    await route.fetch();
    await route.abort();
  });
  await panel(page)
    .getByRole("checkbox", { name: /我已确认对固定/ })
    .check();
  await panel(page)
    .getByRole("button", { name: "提交批量整理", exact: true })
    .click();
  await expect(
    panel(page).getByRole("heading", { name: "批量整理请求待确认" }),
  ).toBeVisible();
  expect(
    await page.evaluate(() => JSON.stringify(sessionStorage)),
  ).not.toContain(secret);
  await page.reload();
  await page.goto(base + "/organization-batches#token=browser-test-session");
  await panel(page)
    .getByRole("button", { name: "查证批量整理", exact: true })
    .click();
  await done(page);
  expect((await facts(page, ids[0])).note).toBe(secret);
  expect(JSON.stringify(await summary(page))).not.toContain(secret);
  expect(await panel(page).innerText()).not.toContain(secret);
});

test("B2.2 NOT_FOUND retries the same note command and rejects altered text", async ({
  page,
}) => {
  const { ids } = await begin(page);
  const text = "同key原正文";
  await page.route("**/api/organization-batches", (route) =>
    route.request().method() === "POST" ? route.abort() : route.continue(),
  );
  await submit(page, "NOTE", text);
  await expect(
    panel(page).getByRole("heading", { name: "批量整理请求待确认" }),
  ).toBeVisible();
  const pending = await page.evaluate(() =>
    sessionStorage.getItem("pvi.pending"),
  );
  await page.unroute("**/api/organization-batches");
  await page.reload();
  await page.goto(base + "/organization-batches#token=browser-test-session");
  await panel(page)
    .getByRole("button", { name: "查证批量整理", exact: true })
    .click();
  await expect(
    panel(page).getByText("尚无回执不表示未提交", { exact: false }),
  ).toBeVisible();
  await panel(page).getByLabel("重填原批量备注", { exact: true }).fill("wrong");
  await panel(page)
    .getByRole("button", { name: "重试原批量请求", exact: true })
    .click();
  await expect(
    panel(page).getByText("UNCONFIRMED_OPERATION", { exact: false }),
  ).toBeVisible();
  expect(await page.evaluate(() => sessionStorage.getItem("pvi.pending"))).toBe(
    pending,
  );
  await panel(page).getByLabel("重填原批量备注", { exact: true }).fill(text);
  await panel(page)
    .getByRole("button", { name: "重试原批量请求", exact: true })
    .click();
  await done(page);
  expect((await facts(page, ids[0])).note).toBe(text);
});

test("B2.2 queued cancel, same-scope retry, undo cancellation and undo-only resume", async ({
  page,
}) => {
  await begin(page);
  await fixture(page, true);
  try {
    await submit(page, "NOTE", "取消恢复备注");
    await expect(panel(page).getByText(/原范围.*已排队/)).toBeVisible();
    await panel(page)
      .getByRole("button", { name: "取消后续处理", exact: true })
      .click();
    await expect(panel(page).getByText(/原范围.*已取消后续处理/)).toBeVisible();
    await panel(page)
      .getByRole("button", { name: "重试剩余项", exact: true })
      .click();
    await fixture(page, false);
    await done(page);
    await fixture(page, true);
    await panel(page)
      .getByRole("checkbox", { name: /确认撤销原批最多/ })
      .check();
    await panel(page)
      .getByRole("button", { name: "开始撤销此批次", exact: true })
      .click();
    await expect(
      panel(page).getByText(/原范围.*撤销阶段.*已排队/),
    ).toBeVisible();
    await panel(page)
      .getByRole("button", { name: "取消后续撤销", exact: true })
      .click();
    await expect(panel(page).getByText(/原范围.*已取消后续处理/)).toBeVisible();
    await expect(
      panel(page).getByRole("button", { name: "重试剩余项", exact: true }),
    ).toHaveCount(0);
    await panel(page)
      .getByRole("button", { name: "继续撤销未完成项", exact: true })
      .click();
    await fixture(page, false);
    await done(page, "UNDO");
  } finally {
    await fixture(page, false);
  }
});

test("B2.2 a wrong-owner success receipt stays unknown and can resolve without a second batch", async ({
  page,
}) => {
  await begin(page);
  let posts = 0;
  await page.route("**/api/organization-batches", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    posts++;
    const response = await route.fetch(),
      data = await response.json();
    data.command_checksum = "0".repeat(64);
    await route.fulfill({ json: data });
  });
  await submit(page, "CLEAR");
  await expect(
    panel(page).getByText("BATCH_CONTEXT_MISMATCH", { exact: false }),
  ).toBeVisible();
  expect(
    await page.evaluate(() => sessionStorage.getItem("pvi.pending")),
  ).not.toBeNull();
  await panel(page)
    .getByRole("button", { name: "查证批量整理", exact: true })
    .click();
  await done(page);
  expect(posts).toBe(1);
});

test("B2.2 stale tab controls fail safely, preserve the original target and recover current state", async ({
  page,
  context,
}) => {
  await begin(page);
  await fixture(page, true);
  let second: Page | undefined;
  try {
    await submit(page, "NOTE", "多标签页版本控制");
    await expect(panel(page).getByText(/原范围.*已排队/)).toBeVisible();
    const url = page.url(),
      stale = await summary(page);
    second = await context.newPage();
    await second.clock.install();
    await second.route(
      `**/api/organization-batches/${stale.batch_id}`,
      (route) => route.fulfill({ json: stale }),
    );
    await second.goto(url + "#token=browser-test-session");
    await expect(
      panel(second).getByRole("button", { name: "取消后续处理", exact: true }),
    ).toBeEnabled();
    await panel(page)
      .getByRole("button", { name: "取消后续处理", exact: true })
      .click();
    await expect(panel(page).getByText(/原范围.*已取消后续处理/)).toBeVisible();
    await panel(second)
      .getByRole("button", { name: "取消后续处理", exact: true })
      .click();
    await expect(
      panel(second).getByText("REVISION_CONFLICT", { exact: false }),
    ).toBeVisible();
    await expect(
      panel(second).getByRole("button", { name: "取消后续处理", exact: true }),
    ).toBeDisabled();
    await second.clock.runFor(2100);
    await expect(
      panel(second).getByRole("button", { name: "取消后续处理", exact: true }),
    ).toBeDisabled();
    await expect(
      panel(second).getByText("REVISION_CONFLICT", { exact: false }),
    ).toBeVisible();
    await second.unroute(`**/api/organization-batches/${stale.batch_id}`);
    await panel(second)
      .getByRole("button", { name: "刷新批次状态", exact: true })
      .click();
    await expect(
      panel(second).getByText(/原范围.*已取消后续处理/),
    ).toBeVisible();
  } finally {
    await second?.close();
    await fixture(page, false);
  }
});

test("B2.2 saved receipt survives failed read and narrow keyboard UI stays usable", async ({
  page,
}) => {
  await begin(page);
  await page.setViewportSize({ width: 320, height: 800 });
  await panel(page)
    .getByRole("checkbox", { name: /我已确认对固定/ })
    .focus();
  await page.keyboard.press("Space");
  await page.route("**/api/organization-batches/*", (route) =>
    route.request().method() === "GET" ? route.abort() : route.continue(),
  );
  await panel(page)
    .getByRole("button", { name: "提交批量整理", exact: true })
    .click();
  await expect(
    panel(page).getByText("请求已登记", { exact: false }).first(),
  ).toBeVisible();
  expect(
    await page.evaluate(() => sessionStorage.getItem("pvi.pending")),
  ).toBeNull();
  await page.unroute("**/api/organization-batches/*");
  await panel(page)
    .getByRole("button", { name: "刷新批次状态", exact: true })
    .click();
  await done(page);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBeTruthy();
  await expect(panel(page).getByRole("status")).not.toContainText(
    "当前状态读取失败",
  );
  await expect(page.getByText("CONNECTION_LOST", { exact: false })).toHaveCount(
    0,
  );
  const undoBox = await panel(page)
    .getByRole("checkbox", { name: /确认撤销原批最多/ })
    .locator("..")
    .boundingBox();
  expect(undoBox!.width).toBeGreaterThan(100);
  await page.screenshot({
    path: "test-results/b2-2-batch-narrow.png",
    fullPage: true,
  });
});

test("B2.2 damaged owner metadata remains lookup-only after a real reload", async ({
  page,
}) => {
  await begin(page);
  await page.route("**/api/organization-batches", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    await route.fetch();
    await route.abort();
  });
  await submit(page, "CLEAR");
  await expect(
    panel(page).getByRole("heading", { name: "批量整理请求待确认" }),
  ).toBeVisible();
  await page.evaluate((key) => sessionStorage.setItem(key, "{broken"), box);
  await page.reload();
  await page.goto(base + "/organization-batches#token=browser-test-session");
  await expect(
    panel(page).getByRole("button", { name: "重试原批量请求", exact: true }),
  ).toHaveCount(0);
  await panel(page)
    .getByRole("button", { name: "查证批量整理", exact: true })
    .click();
  await done(page);
});

test("B2.2 capability recheck preserves the note draft and requires a fresh confirmation", async ({
  page,
}) => {
  await begin(page);
  await panel(page)
    .getByLabel("批量动作", { exact: true })
    .selectOption("NOTE");
  await panel(page)
    .getByLabel("统一备注", { exact: true })
    .fill("能力切换保留草稿");
  await panel(page)
    .getByRole("checkbox", { name: /我已确认对固定/ })
    .check();
  let available = false;
  await page.route("**/api/capabilities", async (route) => {
    const response = await route.fetch(),
      data = await response.json();
    data.features["assets.batch_organization"].available = available;
    await route.fulfill({ json: data });
  });
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(
    panel(page).getByText("当前服务未开放批量整理", { exact: false }),
  ).toBeVisible();
  await expect(panel(page).getByLabel("统一备注", { exact: true })).toHaveValue(
    "能力切换保留草稿",
  );
  await expect(
    panel(page).getByLabel("统一备注", { exact: true }),
  ).toBeDisabled();
  available = true;
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(
    panel(page).getByLabel("统一备注", { exact: true }),
  ).toBeEnabled();
  await expect(panel(page).getByLabel("统一备注", { exact: true })).toHaveValue(
    "能力切换保留草稿",
  );
  await expect(
    panel(page).getByRole("button", { name: "提交批量整理", exact: true }),
  ).toBeDisabled();
});

test("B2.2 resolved cancel receipt cannot be replaced by an older in-flight read after another tab retries", async ({
  page,
}) => {
  await begin(page);
  await fixture(page, true);
  let release!: () => void;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  try {
    await submit(page, "NOTE", "旧读取不得覆盖当前尝试");
    await expect(panel(page).getByText(/原范围.*已排队/)).toBeVisible();
    const queued = await summary(page);
    await page.route(
      `**/api/organization-batches/${queued.batch_id}/cancel`,
      async (route) => {
        await route.fetch();
        await route.abort();
      },
    );
    await panel(page)
      .getByRole("button", { name: "取消后续处理", exact: true })
      .click();
    await expect(
      panel(page).getByRole("heading", { name: "批量整理请求待确认" }),
    ).toBeVisible();
    const cancelled = await summary(page);
    expect(cancelled.state).toBe("CANCELLED");
    let reached!: () => void;
    const captured = new Promise<void>((resolve) => {
      reached = resolve;
    });
    let first = true;
    await page.route(
      `**/api/organization-batches/${queued.batch_id}`,
      async (route) => {
        if (!first) return route.continue();
        first = false;
        const response = await route.fetch();
        reached();
        await held;
        await route.fulfill({ response });
      },
    );
    await panel(page)
      .getByRole("button", { name: "刷新批次状态", exact: true })
      .click();
    await captured;
    const retry = await page.request.post(
      base + `/api/organization-batches/${queued.batch_id}/retry`,
      {
        headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
        data: {
          expected_revision: cancelled.revision,
          expected_attempt_id: cancelled.latest_attempt_id,
        },
      },
    );
    expect(retry.ok(), await retry.text()).toBeTruthy();
    const latest = await retry.json();
    expect(latest.latest_attempt_id).not.toBe(cancelled.latest_attempt_id);
    await panel(page)
      .getByRole("button", { name: "查证批量整理", exact: true })
      .click();
    await expect(
      panel(page).getByRole("heading", { name: "批量整理请求待确认" }),
    ).toHaveCount(0);
    const delivered = page.waitForResponse((response) =>
      response.url().endsWith(`/api/organization-batches/${queued.batch_id}`),
    );
    release();
    await delivered;
    await expect(panel(page).getByText(/原范围.*已排队/)).toBeVisible();
    await expect(
      panel(page)
        .getByText("当前尝试 " + latest.latest_attempt_id, { exact: false })
        .first(),
    ).toBeVisible();
    await expect(
      panel(page).getByRole("button", { name: "重试剩余项", exact: true }),
    ).toBeDisabled();
  } finally {
    release();
    await fixture(page, false);
  }
});

test("B2.2 same-control-revision progress and lease-exhaustion read states refresh items and attempt history", async ({
  page,
}) => {
  await begin(page);
  await fixture(page, true);
  try {
    await submit(page, "NOTE", "合成协议读取故障注入");
    await expect(panel(page).getByText(/原范围.*已排队/)).toBeVisible();
    const batch = await summary(page);
    const results = panel(page)
      .locator("details")
      .filter({
        has: page.getByText("逐项结果（不显示图片或备注正文）", {
          exact: true,
        }),
      });
    const attempts = panel(page)
      .locator("details")
      .filter({ has: page.getByText("尝试历史", { exact: true }) });
    await attempts.locator("summary").click();
    await expect(results.locator("li").first()).toContainText("尚未处理");
    await expect(attempts.locator("li").first()).toContainText("已排队");
    let phase = "RUNNING";
    // Simulate legal read DTOs: item checkpoints and jobs.claim lease exhaustion
    // do not increment the domain's control revision. No backend fact is forged.
    await page.route(
      `**/api/organization-batches/${batch.batch_id}`,
      async (route) => {
        const response = await route.fetch(),
          data = await response.json();
        data.state = phase;
        data.job_state = phase;
        data.attempt_progress.processed = 1;
        data.counts.success = data.apply_counts.success = 1;
        data.counts.unprocessed = data.apply_counts.unprocessed = 0;
        await route.fulfill({ json: data });
      },
    );
    await page.route(
      `**/api/organization-batches/${batch.batch_id}/items?*`,
      async (route) => {
        const response = await route.fetch(),
          data = await response.json();
        data.items[0].outcome = "SUCCESS";
        data.items[0].attempt_id = batch.latest_attempt_id;
        data.items[0].event_id = "synthetic-read-only-event";
        await route.fulfill({ json: data });
      },
    );
    await page.route(
      `**/api/organization-batches/${batch.batch_id}/attempts`,
      async (route) => {
        const response = await route.fetch(),
          data = await response.json();
        data.items[0].job_state = phase;
        await route.fulfill({ json: data });
      },
    );
    await panel(page)
      .getByRole("button", { name: "刷新批次状态", exact: true })
      .click();
    await expect(panel(page).getByText(/原范围.*处理中/)).toBeVisible();
    await expect(results.locator("li").first()).toContainText("已保存");
    phase = "FAILED";
    await panel(page)
      .getByRole("button", { name: "刷新批次状态", exact: true })
      .click();
    await expect(panel(page).getByText(/原范围.*处理失败/)).toBeVisible();
    await expect(attempts.locator("li").first()).toContainText("处理失败");
  } finally {
    await fixture(page, false);
  }
});

test("B2.2 progress refresh coalesces an in-flight page and preserves the loaded prefix", async ({
  page,
}) => {
  await begin(page, 30);
  await fixture(page, true);
  let release!: () => void;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  try {
    await submit(page, "NOTE", "合成分页读取竞态");
    await expect(panel(page).getByText(/原范围.*已排队/)).toBeVisible();
    const batch = await summary(page);
    const results = panel(page)
      .locator("details")
      .filter({
        has: page.getByText("逐项结果（不显示图片或备注正文）", {
          exact: true,
        }),
      });
    let progress = 0,
      readCount = 0,
      delayPage = true;
    let reached!: () => void;
    const captured = new Promise<void>((resolve) => {
      reached = resolve;
    });
    await page.route(
      `**/api/organization-batches/${batch.batch_id}/items?*`,
      async (route) => {
        readCount++;
        const more = new URL(route.request().url()).searchParams.has("cursor");
        const response = await route.fetch({
          url:
            base +
            `/api/organization-batches/${batch.batch_id}/items?phase=APPLY&limit=50`,
        });
        const data = await response.json();
        for (let i = 0; i < progress; i++) data.items[i].outcome = "SUCCESS";
        data.items = data.items.slice(more ? 15 : 0, more ? 30 : 15);
        data.next_cursor = more ? null : "synthetic-page-two";
        if (more && delayPage) {
          delayPage = false;
          reached();
          await held;
        }
        await route.fulfill({ json: data });
      },
    );
    await page.route(
      `**/api/organization-batches/${batch.batch_id}`,
      async (route) => {
        const response = await route.fetch(),
          data = await response.json();
        data.state = data.job_state = "RUNNING";
        data.attempt_progress.processed = progress;
        data.counts.success = data.apply_counts.success = progress;
        data.counts.unprocessed = data.apply_counts.unprocessed = 30 - progress;
        await route.fulfill({ json: data });
      },
    );
    const url = page.url();
    await page.reload();
    await page.goto(url + "#token=browser-test-session");
    await expect(results.locator("li")).toHaveCount(15);
    await panel(page)
      .getByRole("button", { name: "更多逐项结果", exact: true })
      .click();
    await captured;
    progress = 1;
    await panel(page)
      .getByRole("button", { name: "刷新批次状态", exact: true })
      .click();
    await expect(
      panel(page).getByText("本次尝试已处理 1/30", { exact: false }),
    ).toBeVisible();
    expect(readCount).toBe(2);
    release();
    await expect(results.locator("li").first()).toContainText("已保存");
    await expect(results.locator("li")).toHaveCount(15); // stale append was dropped
    await panel(page)
      .getByRole("button", { name: "更多逐项结果", exact: true })
      .click();
    await expect(results.locator("li")).toHaveCount(30);
    progress = 2;
    await panel(page)
      .getByRole("button", { name: "刷新批次状态", exact: true })
      .click();
    await expect(results.locator("li").nth(1)).toContainText("已保存");
    await expect(results.locator("li")).toHaveCount(30); // refresh kept both loaded pages
  } finally {
    release();
    await fixture(page, false);
  }
});
