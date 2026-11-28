import { test, expect, type Page } from "@playwright/test";
const base = "http://127.0.0.1:8882";
async function start(page: Page, capability = () => true) {
  await page.route("**/api/capabilities", async (route) => {
    const r = await route.fetch();
    const data = await r.json();
    data.features.continuous_browse_v1.available = capability();
    await route.fulfill({ response: r, json: data });
  });
  await page.goto(base + "/browse#token=browser-test-session");
  await page.locator(".browse-card").first().click();
  await expect(page.getByLabel("图片画布").locator("img,canvas")).toBeVisible();
}
test("B3b media resource limit retains qualified preview without legacy fallback", async ({
  page,
}) => {
  let legacy = 0;
  await page.route("**/api/assets/*/content", (route) => {
    legacy++;
    return route.continue();
  });
  await page.route("**/api/browse/media?**", async (route) => {
    if (
      new URL(route.request().url()).searchParams.get("variant") === "original"
    )
      return route.fulfill({
        status: 409,
        json: { error: { code: "MEDIA_RESOURCE_LIMIT" } },
      });
    return route.continue();
  });
  await start(page);
  await page.getByRole("button", { name: "原尺寸", exact: true }).click();
  await expect(
    page.getByText("原图超出资源预算，当前仅支持预览。"),
  ).toBeVisible();
  await expect(page.getByLabel("图片画布").locator("img,canvas")).toBeVisible();
  expect(legacy).toBe(0);
});
test("B3b EXIF original accepts encoded dimensions and verifies oriented decoded dimensions", async ({
  page,
}) => {
  const exifImage = Buffer.from(
        "/9j/4AAQSkZJRgABAQAAAQABAAD/4QAiRXhpZgAATU0AKgAAAAgAAQESAAMAAAABAAYAAAAAAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQgJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAA8AFADASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDxyiiiv388oKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKAP/2Q==",
        "base64",
      );
  let current: { asset_id: string; file_id: string } | null = null;
  await page.route("**/api/browse/navigation", async (route) => {
    const r = await route.fetch();
    const data = await r.json();
    Object.assign(data.current, { width: 60, height: 80, format: "JPEG", original_byte_size: exifImage.byteLength });
    current = data.current;
    await route.fulfill({ response: r, json: data });
  });
  await page.route(/\/api\/assets\/[^/?]+$/, async (route) => {
    const r = await route.fetch();
    const data = await r.json();
    await route.fulfill({
      response: r,
      json: { ...data, width: 60, height: 80, format: "JPEG" },
    });
  });
  await page.route("**/api/browse/media?**", async (route) => {
    if (
      new URL(route.request().url()).searchParams.get("variant") !== "original"
    )
      return route.continue();
    await route.fulfill({
      status: 200,
      contentType: "image/jpeg",
      headers: {
        "X-PVI-Media": JSON.stringify({
          ...current,
          variant: "original",
          width: 80,
          height: 60,
          format: "JPEG",
        }),
      },
      body: exifImage,
    });
  });
  await start(page);
  await page.getByRole("button", { name: "原尺寸", exact: true }).click();
  const image = page.getByLabel("图片画布").locator("img,canvas");
  await expect(image).toBeVisible();
  await expect
    .poll(() =>
      image.evaluate((img: HTMLImageElement | HTMLCanvasElement) => [
        img instanceof HTMLCanvasElement ? img.width : img.naturalWidth,
        img instanceof HTMLCanvasElement ? img.height : img.naturalHeight,
      ]),
    )
    .toEqual([60, 80]);
  await expect(page.getByLabel("缩放比例")).toHaveText("100%");
});
test("B3b capability revocation drops qualified image without old content fallback", async ({
  page,
}) => {
  let available = true,
    legacy = 0;
  await page.route("**/api/assets/*/content", (route) => {
    legacy++;
    return route.continue();
  });
  await start(page, () => available);
  available = false;
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(page.getByLabel("图片画布").locator("img,canvas")).toHaveCount(
    0,
  );
  expect(legacy).toBe(0);
});

test("B3b changing media owner hides old blob immediately and retains canvas focus", async ({
  page,
}) => {
  await start(page);
  await page.getByRole("button", { name: "原尺寸", exact: true }).click();
  await expect(page.getByLabel("缩放比例")).toHaveText("100%");
  const canvas = page.getByLabel("图片画布");
  await expect(page.getByRole("button", {name:"放大图片"})).toBeEnabled();
  await expect(canvas.locator("canvas")).toHaveAttribute("data-media-owner", /:original$/);
  const oldSource = await canvas
    .locator("img,canvas")
    .getAttribute("data-media-owner");
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  let originals = 0;
  await page.route("**/api/browse/media?**", async (route) => {
    if (
      new URL(route.request().url()).searchParams.get("variant") === "original"
    )
      originals++;
    await gate;
    await route.continue();
  });
  await canvas.focus();
  await page.keyboard.press("ArrowRight");
  await expect(
    page.getByRole("button", { name: "下一张", exact: true }),
  ).toBeEnabled();
  await expect(canvas.locator("img,canvas")).toHaveCount(0);
  await expect(canvas).toBeFocused();
  expect(originals).toBe(0);
  release();
  await expect(canvas.locator("img,canvas")).toBeVisible();
  await expect(canvas.locator("img,canvas")).not.toHaveAttribute(
    "data-media-owner",
    oldSource!,
  );
  await expect(canvas).toBeFocused();
});
