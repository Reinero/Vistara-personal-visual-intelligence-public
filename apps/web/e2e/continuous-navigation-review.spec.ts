import { test, expect, type Page } from "@playwright/test";

async function open(page: Page, selectFirst = false) {
  await page.route("**/api/capabilities", async (route) => {
    const response = await route.fetch(),
      body = await response.json();
    if (body.features?.continuous_browse_v1)
      body.features.continuous_browse_v1.available = true;
    await route.fulfill({ response, json: body });
  });
  await page.goto("http://127.0.0.1:8882/browse#token=browser-test-session");
  if (selectFirst)
    await page
      .getByRole("checkbox", { name: /^选择图片 / })
      .first()
      .check();
  await page.locator(".browse-card").first().click();
  await expect(page.getByLabel("图片画布").locator("img,canvas")).toBeVisible();
}

test("review: held navigation stays bounded and late result cannot reopen another page", async ({
  page,
}) => {
  await open(page);
  let requests = 0,
    release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route("**/api/browse/navigation", async (route) => {
    if (route.request().postDataJSON().action !== "NEXT")
      return route.continue();
    requests++;
    const response = await route.fetch();
    await gate;
    await route.fulfill({ response }).catch(() => {});
  });
  await page.getByLabel("图片画布").focus();
  await page.keyboard.press("ArrowRight");
  await expect.poll(() => requests).toBe(1);
  for (let i = 0; i < 15; i++) await page.keyboard.press("ArrowRight");
  expect(requests).toBe(1);
  await page.getByRole("button", { name: "返回浏览结果", exact: true }).click();
  await expect(page.locator(".browse-card")).toHaveCount(30);
  release();
  await expect(page.getByLabel("连续浏览导航")).toHaveCount(0);
  await expect(page).toHaveURL(/\/browse$/);
});

test("review: rejected Browser Back preserves organization draft and preview", async ({
  page,
}) => {
  await open(page);
  await page
    .getByLabel("图片备注", { exact: true })
    .fill("unsaved navigation review");
  const originalURL = page.url();
  let rejected = 0;
  page.on("dialog", async (dialog) => {
    rejected++;
    await dialog.dismiss();
  });
  await page.goBack();
  await expect.poll(() => rejected).toBe(1);
  await expect(page).toHaveURL(originalURL);
  await page.goBack();
  await expect.poll(() => rejected).toBe(2);
  await expect(page).toHaveURL(originalURL);
  await expect(page.getByLabel("图片备注", { exact: true })).toHaveValue(
    "unsaved navigation review",
  );
  await expect(page.getByLabel("连续浏览导航")).toBeVisible();
});

test("review: changing session while READY removes the old qualified image", async ({
  page,
}) => {
  await open(page);
  await page.evaluate(() => {
    location.hash = "token=invalid-new-session";
  });
  await expect(page.getByLabel("图片画布").locator("img,canvas")).toHaveCount(
    0,
  );
  await expect(page.getByLabel("连续浏览导航")).toHaveCount(0);
});

test("review: Escape leaves fullscreen before leaving the result set", async ({
  page,
}) => {
  await open(page);
  await page.getByRole("button", { name: "全屏查看", exact: true }).click();
  await expect
    .poll(() => page.evaluate(() => !!document.fullscreenElement))
    .toBe(true);
  await page.keyboard.press("Escape");
  // Chromium headless may not route native Escape to fullscreen; explicitly emulate its native exit when needed.
  if (await page.evaluate(() => !!document.fullscreenElement))
    await page.evaluate(() => document.exitFullscreen());
  await expect(page.getByLabel("连续浏览导航")).toBeVisible();
  await page.getByRole("button", { name: "返回浏览结果", exact: true }).focus();
  await expect
    .poll(() => page.evaluate(() => document.fullscreenElement === null))
    .toBe(true);
  await page.waitForTimeout(220);
  await page.keyboard.press("Escape");
  await expect(page.locator(".browse-card")).toHaveCount(30);
});

test("review: unfrozen selection survives image navigation and same-page Back without confirmation", async ({
  page,
}) => {
  let confirmations = 0;
  page.on("dialog", async (dialog) => {
    confirmations++;
    await dialog.dismiss();
  });
  await open(page, true);
  const firstURL = page.url();
  await page.getByRole("button", { name: "下一张", exact: true }).click();
  await expect(page).not.toHaveURL(firstURL);
  await page.goBack();
  await expect(page.locator(".browse-card")).toHaveCount(30);
  await expect(
    page.getByRole("checkbox", { name: /^选择图片 / }).first(),
  ).toBeChecked();
  expect(confirmations).toBe(0);
});

test("review: retained gallery is hidden and excluded from focus while preview is open", async ({
  page,
}) => {
  await open(page);
  const cards = page.locator(".browse-card");
  await expect(cards).toHaveCount(30);
  await expect(cards.first()).toBeHidden();
  await expect(page.getByLabel("浏览排序")).toBeHidden();
  await cards.first().evaluate((node) => {
    node.setAttribute("data-review-retained", "same-node");
  });
  for (let i = 0; i < 12; i++) {
    await page.keyboard.press("Tab");
    expect(
      await page.evaluate(() =>
        Boolean(document.activeElement?.closest("[hidden]")),
      ),
    ).toBe(false);
  }
  await page.getByRole("button", { name: "返回浏览结果", exact: true }).click();
  await expect(cards.first()).toBeVisible();
  await expect(cards.first()).toHaveAttribute(
    "data-review-retained",
    "same-node",
  );
  await expect(page.getByLabel("浏览排序")).toBeVisible();
});

test("review: returning gallery stays hidden when qualification fails and retries before restoring focus", async ({
  page,
}) => {
  await open(page);
  let reject = true;
  await page.route("**/api/browse/assets", (route) =>
    reject
      ? route.fulfill({
          status: 503,
          json: {
            error: {
              code: "SYNTHETIC_READ_FAILED",
              message: "retry qualification",
            },
          },
        })
      : route.continue(),
  );
  await page.getByRole("button", { name: "返回浏览结果", exact: true }).click();
  await expect(
    page.getByText("浏览结果核验失败，旧缩略图暂不显示。"),
  ).toBeVisible();
  await expect(page.locator(".browse-card").first()).toBeHidden();
  reject = false;
  await page.getByRole("button", { name: "重新核验浏览结果" }).click();
  await expect(page.locator(".browse-card").first()).toBeVisible();
  await expect(page.locator(".browse-card").first()).toBeFocused();
});
