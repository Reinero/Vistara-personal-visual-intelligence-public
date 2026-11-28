import { test, expect } from "@playwright/test";
const base = "http://127.0.0.1:8880";
const headers = { Authorization: "Bearer browser-test-session" };

test("correction reads gate writes, lost receipts refresh history and only current events retract", async ({
  page,
}) => {
  const assets = await (
    await page.request.get(base + "/api/assets", { headers })
  ).json();
  const asset = (assets.items || assets.assets)[0];
  const response = await page.request.post(base + "/api/tags/concepts", {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data: {
      canonical_name: "审查概念",
      slug: "audit_" + crypto.randomUUID().replaceAll("-", ""),
      type: "general",
      aliases: [],
    },
  });
  expect(response.ok()).toBeTruthy();
  const concept = await response.json();
  let release!: () => void;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route("**/api/tags/corrections?*", async (route) => {
    await held;
    await route.continue();
  });
  await page.goto(base + `/tags/${asset.asset_id}#token=browser-test-session`);
  const panel = page.getByRole("region", { name: "有效标签工作台" });
  const add = panel.getByRole("button", {
    name: "添加已确认标签",
    exact: true,
  });
  await expect(add).toBeDisabled();
  release();
  await expect(add).toBeEnabled();
  await panel
    .getByLabel("添加已确认概念", { exact: true })
    .selectOption(concept.concept_id);
  await page.route(
    "**/api/tags/corrections",
    async (route) => {
      await route.fetch();
      await route.abort("failed");
    },
    { times: 1 },
  );
  await add.click();
  await expect(
    panel.getByRole("button", { name: "查证标签修改" }),
  ).toBeVisible();
  await panel.getByRole("button", { name: "查证标签修改" }).click();
  await expect(panel.getByRole("button", { name: /撤销纠错/ })).toHaveCount(1);
  await expect(add).toBeEnabled();
  await add.click();
  await expect(panel.getByText("ADD_CONFIRMED · revision 2")).toBeVisible();
  await expect(panel.getByRole("button", { name: /撤销纠错/ })).toHaveCount(1);
  await panel.getByRole("button", { name: /撤销纠错/ }).click();
  await expect(panel.getByText("RETRACT · revision 3")).toBeVisible();
  await expect(panel.getByRole("button", { name: /撤销纠错/ })).toHaveCount(1);
  await panel.getByRole("button", { name: /撤销纠错/ }).click();
  await expect(panel.getByText("RETRACT · revision 4")).toBeVisible();
  await expect(panel.getByRole("button", { name: /撤销纠错/ })).toHaveCount(0);
});
