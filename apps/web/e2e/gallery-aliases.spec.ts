import { expect, test } from "@playwright/test";

test("gallery previews collisions, recovers a lost save receipt and retracts only the selected alias", async ({
  page,
}) => {
  const url = "http://127.0.0.1:8880/#token=browser-test-session";
  const target = {
    concept_id: "concept",
    slug: "red_eyes",
    display_name: "红眼睛",
    aliases: ["红色眼睛"],
  };
  const other = {
    alias_id: "keep",
    concept_id: target.concept_id,
    alias: "保留词",
    created_revision: 1,
    retracted_revision: null,
  };
  let revision = 1;
  let saved: {
    alias_id: string;
    concept_id: string;
    alias: string;
    created_revision: number;
    retracted_revision: number | null;
  } | null = null;
  let key = "";
  let writes = 0;
  const context = () => ({
    store_id: "test-store",
    revision,
    taxonomy_revision: 3,
  });
  const response = () => ({ ...context(), record: saved });
  await page.route("**/api/tags/resolve-name?*", (route) =>
    route.fulfill({
      json: {
        ...context(),
        status: "RESOLVED",
        matches: [{ concept: target, origin: "CATALOGUE" }],
      },
    }),
  );
  await page.route(/\/api\/tags\/user-aliases(?:[/?]|$)/, async (route) => {
    const request = route.request();
    const { pathname, searchParams } = new URL(request.url());
    if (request.method() === "GET") {
      expect(searchParams.get("concept_id")).toBe(target.concept_id);
      const items =
        saved && saved.retracted_revision === null ? [other, saved] : [other];
      return route.fulfill({
        json: { ...context(), items, next_cursor: null },
      });
    }
    const body = request.postDataJSON();
    if (pathname.endsWith("/preview")) {
      expect(body.concept_id).toBe(target.concept_id);
      const can_add = body.alias !== "红色眼睛";
      return route.fulfill({
        json: {
          ...context(),
          alias: body.alias,
          concept: target,
          can_add,
          matches: can_add ? [] : [{ concept: target }],
        },
      });
    }
    writes++;
    if (pathname.endsWith("/retract")) {
      expect(pathname).toBe("/api/tags/user-aliases/retract-me/retract");
      if (body.expected_revision !== revision)
        return route.fulfill({
          status: 409,
          json: { error: { code: "ALIAS_CONTEXT_CHANGED" } },
        });
      expect(body.expected_taxonomy_revision).toBe(3);
      saved!.retracted_revision = ++revision;
      return route.fulfill({ json: response() });
    }
    expect(body).toEqual({
      alias: "赤瞳",
      concept_id: target.concept_id,
      expected_revision: 1,
      expected_taxonomy_revision: 3,
    });
    key = request.headers()["idempotency-key"];
    saved = {
      alias_id: "retract-me",
      concept_id: target.concept_id,
      alias: body.alias,
      created_revision: ++revision,
      retracted_revision: null,
    };
    await route.abort(); // The service saved; the browser did not see the response.
  });
  await page.route("**/api/operations/resolve", (route) => {
    expect(route.request().postDataJSON()).toEqual({
      method: "POST",
      path: "/api/tags/user-aliases",
      idempotency_key: key,
    });
    return route.fulfill({ json: { state: "FOUND", result: response() } });
  });
  await page.goto(url);
  const panel = page.getByRole("region", { name: "图库别名管理" });
  await page.getByRole("button", { name: "管理别名", exact: true }).click();
  await panel.getByRole("textbox", { name: "目标概念" }).fill("红眼睛");
  await panel.getByRole("button", { name: "查找概念" }).click();
  await expect(
    panel.getByRole("button", { name: "撤销别名 保留词" }),
  ).toBeVisible();
  const alias = panel.getByRole("textbox", { name: "新别名" });
  await alias.fill("红色眼睛");
  await panel.getByRole("button", { name: "预览别名" }).click();
  await expect(panel.getByRole("alert")).toContainText("该词已被登记");
  await expect(panel.getByRole("button", { name: "保存别名" })).toHaveCount(0);
  await alias.fill("赤瞳");
  await panel.getByRole("button", { name: "预览别名" }).click();
  await expect(
    panel.getByText("将「赤瞳」关联到「红眼睛」(red_eyes)。"),
  ).toBeVisible();
  expect(writes).toBe(0);
  await panel.getByRole("button", { name: "保存别名" }).click();
  await expect(
    panel.getByRole("button", { name: "查证别名操作" }),
  ).toBeVisible();
  await page.goto(url);
  await panel.getByRole("button", { name: "查证别名操作" }).click();
  const retract = panel.getByRole("button", { name: "撤销别名 赤瞳" });
  await expect(retract).toBeVisible();
  expect(writes).toBe(1);
  revision++;
  await retract.click();
  await panel.getByRole("button", { name: "确认撤销" }).click();
  await expect(panel.getByRole("alert")).toContainText("别名或词表已更新");
  await expect(retract).toBeVisible();
  await panel.getByRole("button", { name: "刷新别名" }).click();
  await retract.click();
  await expect(
    panel.getByText("撤销「赤瞳」与「红眼睛」的关联？"),
  ).toBeVisible();
  await panel.getByRole("button", { name: "确认撤销" }).click();
  await expect(panel.getByText("已撤销所选别名。")).toBeVisible();
  await expect(retract).toHaveCount(0);
  await expect(
    panel.getByRole("button", { name: "撤销别名 保留词" }),
  ).toBeVisible();
});
