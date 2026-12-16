import { test, expect, type Page } from "@playwright/test";
const errors = new WeakMap<Page, string[]>();
test.beforeEach(async ({ page }) => {
  const e: string[] = [];
  errors.set(page, e);
  page.on("pageerror", (x) => e.push(x.message));
  page.on("console", (x) => {
    if (x.type() === "error") e.push(x.text());
  });
  page.on("response", (r) => {
    if (r.status() >= 400) e.push(r.url());
  });
  page.on("request", (r) => {
    if (
      !r
        .url()
        .startsWith(
          "http://127.0.0.1:4187/Vistara-personal-visual-intelligence-public/",
        ) ||
      r.method() !== "GET" ||
      !["document", "stylesheet", "script", "image"].includes(r.resourceType())
    )
      e.push(r.url());
  });
});
test.afterEach(({ page }) => {
  expect(errors.get(page)).toEqual([]);
});
const shot = async (page: Page, name: string) => {
  await page.evaluate(async () => {
    await document.fonts.ready;
    await Promise.all([...document.images].map((i) => i.decode()));
  });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth - innerWidth,
    ),
  ).toBeLessThanOrEqual(0);
  await page.screenshot({
    path:
      "test-results/" +
      (process.env.SHOWCASE_MODE === "internal" ? "internal" : "public") +
      "/" +
      name +
      ".png",
    fullPage: true,
    animations: "disabled",
  });
};
for (const [width, height] of [
  [1440, 900],
  [1280, 720],
  [768, 1024],
  [390, 844],
]) {
  test("exhibit " + width, async ({ page }) => {
    await page.setViewportSize({ width, height });
    const b = (name: string) => page.getByRole("button", { name, exact: true });
    const tab = (t: string) =>
      page.locator(".tools").getByText(t, { exact: true }).click();
    await page.goto("./");
    await expect(b("Moonlight")).toBeVisible();
    await shot(page, width + "-overview");
    await page.getByText("开始体验").click();
    await b("自由探索").click();
    await shot(page, width + "-demo");
    await b("引导体验").click();
    await tab("白发");
    await expect(page.locator(".gallery button")).toHaveCount(4);
    await tab("奇幻");
    await expect(page.locator(".gallery button")).toHaveCount(2);
    await b("自由探索").click();
    await expect(page.locator(".gallery button")).toHaveCount(2);
    await b("引导体验").click();
    await shot(page, width + "-guided");
    await b("Silver Echo").focus();
    await page.keyboard.press("Enter");
    await b("加入收藏").click();
    await expect(b("取消收藏")).toBeVisible();
    await shot(page, width + "-detail");
    await page.keyboard.press("Escape");
    await expect(b("Silver Echo")).toBeFocused();
    await b("对照候选").click();
    await expect(
      page.locator(".distribution").getByText("A 组 · 3", { exact: true }),
    ).toBeVisible();
    await shot(page, width + "-compare");
    await b("确认归组").click();
    await expect(
      page.locator(".distribution").getByText("A 组 · 4", { exact: true }),
    ).toBeVisible();
    await expect(page.getByText("待确认 · 1")).toBeVisible();
    await shot(page, width + "-assigned");
    await b("撤销归组").click();
    await expect(
      page.locator(".distribution").getByText("A 组 · 3", { exact: true }),
    ).toBeVisible();
    await expect(page.getByText("待确认 · 2")).toBeVisible();
    await page
      .locator(".distribution")
      .getByText("B 组 · 1", { exact: true })
      .click();
    await b("确认归组").click();
    await b("确认归组").click();
    await expect(b("确认归组")).toBeDisabled();
    await b("撤销归组").click();
    await b("撤销归组").click();
    await page.locator("aside").getByText("我的收藏").click();
    await expect(page.locator(".gallery button")).toHaveCount(1);
    await b("Silver Echo").click();
    await b("取消收藏").click();
    await page.keyboard.press("Escape");
    await expect(page.getByText("还没有收藏")).toBeVisible();
    await b("重置演示").click();
    await expect(page.locator(".gallery button")).toHaveCount(12);
    await page.getByText("工程实践", { exact: true }).click();
    await shot(page, width + "-engineering");
    await b("批次耗时").click();
    await expect(page.getByText(/缩短约 22/)).toBeVisible();
    await shot(page, width + "-batch");
    for (const t of await page.locator(".caseTabs button").all())
      await t.click();
    for (const t of await page.locator(".arch button").all()) await t.click();
    await expect(page.locator(".arch a")).toHaveAttribute(
      "href",
      /external_mcp.py/,
    );
  });
}
test("direct hash, offline, history, reset and no results", async ({
  page,
  context,
}) => {
  await page.goto("./#demo");
  await page.reload();
  await expect(page.locator(".gallery button")).toHaveCount(12);
  await page.evaluate(() =>
    Promise.all([...document.images].map((i) => i.decode())),
  );
  await context.setOffline(true);
  const q = page.getByRole("textbox");
  await q.fill("silver");
  await expect(page.locator(".gallery button")).toHaveCount(1);
  await q.fill("missing");
  await expect(page.getByText("没有符合条件的图片")).toBeVisible();
  await page.locator(".tools").getByText("清空").click();
  await page.getByLabel("切换网格密度").click();
  await page.getByLabel("切换侧栏").click();
  await page.getByLabel("重置演示").click();
  await page.getByRole("button", { name: "Moonlight" }).click();
  await page.getByText("加入收藏").click();
  await page.keyboard.press("Escape");
  await page.locator("aside").getByText("人物整理").click();
  await page.getByText("确认归组", { exact: true }).click();
  await page.getByText("人物扫描实测").click();
  await expect(page.locator(".plot")).toBeVisible();
  await page.goBack();
  await expect(page.getByText("A 组 · 4", { exact: true })).toBeVisible();
  await page.getByLabel("重置演示").click();
  await expect(page.locator(".saved")).toHaveCount(0);
  await page.locator("aside").getByText("人物整理").click();
  await expect(page.getByText("A 组 · 3", { exact: true })).toBeVisible();
  await page.goForward();
  await expect(page.locator(".plot")).toBeVisible();
  await context.setOffline(false);
  await page.goto("./#unknown");
  await expect(page.locator(".hero")).toBeVisible();
});

test("feature links, keyboard traversal and guided closure", async ({
  page,
}) => {
  await page.goto("./");
  await page.keyboard.press("Tab");
  await expect(page.locator("header .brand")).toBeFocused();
  await page.locator(".story a").nth(2).click();
  await expect(page.locator(".arch a")).toHaveAttribute(
    "href",
    /psd_preview.py/,
  );
  await page.goBack();
  await page.locator(".story a").nth(3).click();
  await expect(page.locator(".arch a")).toHaveAttribute(
    "href",
    /external_mcp.py/,
  );
  await page.goBack();
  await page.getByText("开始体验").click();
  await expect(page.locator(".guide")).toBeVisible();
  await page.locator(".tools").getByText("白发").click();
  await page.locator(".tools").getByText("奇幻").click();
  await page.getByText("打开目标图").click();
  await page.getByText("加入收藏").click();
  await page.getByLabel("关闭详情").click();
  await page.getByText("对照候选").click();
  await page.getByText("确认归组", { exact: true }).click();
  await expect(page.locator(".guide")).toContainText("已完成");
  await page.getByText("查看实测").click();
  await expect(page.getByText("公开实验报告")).toHaveAttribute(
    "href",
    /b82962c.+People-GPU-Benchmark.md/,
  );
});
test("Pages cold direct routes and refresh", async ({ page }) => {
  for (const [route, selector] of [
    ["overview", ".hero"],
    ["engineering", ".plot"],
    ["demo", ".work"],
  ]) {
    await page.goto("./#" + route);
    await expect(page.locator(selector)).toBeVisible();
    await page.reload();
    await expect(page.locator(selector)).toBeVisible();
  }
});

test("language links preserve route and demo state", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 844 });
  await page.goto("./?lang=en#overview");
  await expect(page.getByRole("link", { name: "Try the demo" })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(
    320,
  );
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("./#demo");
  await expect(page.locator("html")).toHaveAttribute("lang", "zh-CN");
  const switcher = page.locator(".language-switch");
  const english = switcher.getByRole("link", { name: "ENGLISH" });
  const chinese = switcher.getByRole("link", { name: "中文" });
  await page.getByRole("button", { name: "Silver Echo", exact: true }).click();
  await page.getByRole("button", { name: "加入收藏" }).click();
  await page.keyboard.press("Escape");
  await english.click();
  await expect(page).toHaveURL(/\?lang=en#demo$/);
  await expect(page.locator("html")).toHaveAttribute("lang", "en");
  await expect(english).toHaveAttribute("aria-current", "page");
  await expect(page.locator(".saved")).toHaveCount(1);
  await page
    .getByRole("searchbox", { name: "Search library" })
    .or(page.getByRole("textbox", { name: "Search library" }))
    .fill("white hair");
  await expect(page.locator(".gallery button")).toHaveCount(4);
  await chinese.click();
  await expect(page).toHaveURL(/\/#[d]emo$/);
  await expect(page.locator(".saved")).toHaveCount(1);
  await page.goBack();
  await expect(english).toHaveAttribute("aria-current", "page");
  await page
    .getByRole("navigation")
    .getByRole("link", { name: "Engineering" })
    .click();
  await page.reload();
  await expect(page).toHaveURL(/\?lang=en#engineering$/);
  await expect(page.getByText("1.69× throughput")).toBeVisible();
  await page.getByRole("button", { name: "Batch time" }).click();
  await expect(page.getByText("About 22% less time")).toBeVisible();
  await page.getByRole("button", { name: /Dual-model tagging jobs/ }).click();
  await expect(
    page.getByText("Level C · Engineering Case Study"),
  ).toBeVisible();
  await expect(page.locator(".track")).toHaveCount(0);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth - innerWidth,
    ),
  ).toBeLessThanOrEqual(0);
});
