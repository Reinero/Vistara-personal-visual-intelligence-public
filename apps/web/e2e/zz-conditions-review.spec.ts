import { test, expect } from "@playwright/test";
test("late normalization cannot restore cleared conditions or overwrite edited tree", async ({
  page,
}) => {
  await page.goto("http://127.0.0.1:8880/search#token=browser-test-session");
  const editor = page.getByRole("group", {
    name: "搜索硬筛选条件",
    exact: true,
  });
  const input = editor.getByLabel("搜索硬筛选条件", { exact: true });
  await input.fill("raw_tag:test_shape");
  let release!: () => void;
  let started!: () => void;
  let reached = new Promise<void>((r) => (started = r));
  let held = new Promise<void>((r) => (release = r));
  await page.route("**/api/query/normalize", async (route) => {
    const response = await route.fetch();
    started();
    await held;
    await route.fulfill({ response });
  });
  await editor
    .getByRole("button", { name: "校验并编辑结构", exact: true })
    .click();
  await reached;
  await editor.getByRole("button", { name: "清空条件", exact: true }).click();
  release();
  await expect(input).toHaveValue("");
  await page.unroute("**/api/query/normalize");
  await input.fill("raw_tag:test_shape");
  await editor
    .getByRole("button", { name: "校验并编辑结构", exact: true })
    .click();
  await expect(editor.getByLabel("条件值", { exact: true })).toHaveValue(
    "test_shape",
  );
  reached = new Promise<void>((r) => (started = r));
  held = new Promise<void>((r) => (release = r));
  await page.route("**/api/query/normalize", async (route) => {
    const response = await route.fetch();
    started();
    await held;
    await route.fulfill({ response });
  });
  await editor
    .getByRole("button", { name: "应用结构到条件草稿", exact: true })
    .click();
  await reached;
  await editor.getByLabel("条件值", { exact: true }).fill("latest_shape");
  release();
  await expect(editor.getByLabel("条件值", { exact: true })).toHaveValue(
    "latest_shape",
  );
  await expect(input).toHaveValue("raw_tag:test_shape");
});
