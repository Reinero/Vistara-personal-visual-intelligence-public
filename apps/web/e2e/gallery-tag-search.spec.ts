import { expect, test } from "@playwright/test";

test("gallery searches exact labels with source evidence across pages and scope changes", async ({
  page,
}) => {
  const label = ' tag:"with\\syntax ';
  const projection = "synthetic-projection";
  let members = ["wd", "pix"];
  await page.route("**/api/tags/source-set-state", (route) =>
    route.fulfill({
      json: {
        active_source_set_id: "synthetic-sources",
        projection_id: projection,
        activation_revision: 1,
        projection_format: "SOURCE_SET_V3",
        valid: true,
        members: members.map((source_id) => ({
          source_id,
          profile_id: source_id,
        })),
      },
    }),
  );
  await page.route("**/api/tags/model-sources?*", (route) =>
    route.fulfill({
      json: {
        items: [
          { source_id: "wd", display_name: "Model A" },
          { source_id: "pix", display_name: "Model B" },
        ],
      },
    }),
  );
  const unfiltered = page.waitForResponse(
    (res) => new URL(res.url()).pathname === "/api/assets",
  );
  await page.goto("http://127.0.0.1:8880/#token=browser-test-session");
  const [first, second, third] = (await (await unfiltered).json()).items;
  const model = (source_id: string, raw_tag = label) => ({
    origin: "MODEL",
    source_id,
    raw_tag,
  });
  let respondToSlowScope = () => {};
  let slowScopeStarted = () => {};
  const slowScope = new Promise<void>((resolve) => {
    respondToSlowScope = resolve;
  });
  const started = new Promise<void>((resolve) => {
    slowScopeStarted = resolve;
  });
  await page.route("**/api/assets?*", async (route) => {
    const { searchParams } = new URL(route.request().url());
    if (!searchParams.has("filter_query")) return route.continue();
    expect(searchParams.get("filter_query")).toBe(
      `raw_tag:${JSON.stringify(label)}`,
    );
    expect(searchParams.get("query_schema_version")).toBe("3");
    const scope = JSON.parse(searchParams.get("prediction_scope")!);
    let items,
      nextCursor = null;
    if (scope.selection === "ALL_ACTIVE") {
      if (searchParams.has("cursor")) {
        items = [
          { ...first, matched_evidence: [model("wd"), model("pix")] },
          { ...second, matched_evidence: [model("pix")] },
        ];
      } else {
        items = [
          {
            ...first,
            matched_evidence: [model("wd"), model("pix"), model("pix")],
          },
          {
            ...third,
            matched_evidence: [
              model("pix", "unrelated"),
              { origin: "USER", raw_tag: label },
            ],
          },
        ];
        nextCursor = "second-page";
      }
    } else if (scope.support === "ALL") {
      expect(searchParams.get("label_scope")).toBe("PREDICTED");
      expect(scope.source_ids).toEqual(["wd", "pix"]);
      items = [{ ...first, matched_evidence: [model("wd"), model("pix")] }];
    } else {
      expect(searchParams.get("label_scope")).toBe("EFFECTIVE");
      const [id] = scope.source_ids;
      if (id === "wd") {
        slowScopeStarted();
        await slowScope;
      }
      items = [
        { ...first, matched_evidence: [model(id)] },
        ...(id === "pix" ? [{ ...second, matched_evidence: [model(id)] }] : []),
      ];
    }
    await route.fulfill({
      json: {
        items,
        next_cursor: nextCursor,
        projection_version: projection,
        source_set_id: "synthetic-sources",
      },
    });
  });
  const form = page.getByRole("form", { name: "按标签搜图" });
  const range = form.getByRole("combobox", { name: "标签模型范围" });
  const input = form.getByRole("textbox");
  const cards = page.locator("button[data-asset-id]");
  const card = (assetId: string) =>
    page.locator(`button[data-asset-id="${assetId}"]`);
  await input.fill(label);
  expect(
    await input.evaluate((node) =>
      node.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "Enter",
          bubbles: true,
          cancelable: true,
          isComposing: true,
        }),
      ),
    ),
  ).toBe(false);
  await form.getByRole("button", { name: "搜图", exact: true }).click();
  await expect(cards).toHaveCount(2);
  await expect(card(first.asset_id).locator(".gallery-model")).toHaveText([
    "Model A",
    "Model B",
  ]);
  await expect(card(third.asset_id).locator(".gallery-model")).toHaveCount(0);
  await page.getByRole("button", { name: /加载更多/ }).click();
  await expect(cards).toHaveCount(3);
  await expect(card(second.asset_id).locator(".gallery-model")).toHaveText([
    "Model B",
  ]);
  await range.selectOption("wd");
  await started;
  await expect(cards).toHaveCount(0);
  await range.selectOption("pix");
  await expect(cards).toHaveCount(2);
  await expect(card(first.asset_id).locator(".gallery-model")).toHaveText([
    "Model B",
  ]);
  respondToSlowScope();
  await range.selectOption("wd");
  await expect(cards).toHaveCount(1);
  await expect(card(first.asset_id).locator(".gallery-model")).toHaveText([
    "Model A",
  ]);
  await card(first.asset_id).click();
  await page.getByRole("button", { name: "返回图库" }).click();
  await expect(input).toHaveValue(label);
  await expect(range).toHaveValue("wd");
  await range.selectOption("all");
  await expect(cards).toHaveCount(1);
  await expect(card(first.asset_id).locator(".gallery-model")).toHaveText([
    "Model A",
    "Model B",
  ]);
  members = ["pix"];
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(range).toHaveValue("all");
  await expect(range.locator("option:checked")).toHaveText(
    "上次选择的范围已不可用",
  );
  await expect(
    form.getByRole("button", { name: "搜图", exact: true }),
  ).toBeDisabled();
});

test("gallery distinguishes a saved Chinese alias, a withdrawn alias, and an ambiguous name", async ({
  page,
}) => {
  let aliasRevision = 1;
  await page.route("**/api/state/revisions", async (route) => {
    const response = await route.fetch();
    await route.fulfill({
      response,
      json: { ...(await response.json()), tag_aliases_revision: aliasRevision },
    });
  });
  await page.route("**/api/tags/source-set-state", (route) =>
    route.fulfill({
      json: {
        active_source_set_id: "set",
        projection_id: "projection",
        projection_format: "SOURCE_SET_V3",
        valid: true,
        members: [{ source_id: "wd" }, { source_id: "pix" }],
      },
    }),
  );
  await page.route("**/api/tags/model-sources?*", (route) =>
    route.fulfill({
      json: {
        items: [
          { source_id: "wd", display_name: "WD" },
          { source_id: "pix", display_name: "PixAI" },
        ],
      },
    }),
  );
  await page.route("**/api/tags/resolve-name?*", (route) =>
    route.fulfill({
      json: {
        status: "AMBIGUOUS",
        revision: aliasRevision,
        matches: [
          {
            concept: {
              concept_id: "eye",
              slug: "red_eyes",
              display_name: "红眼睛",
            },
          },
          {
            concept: {
              concept_id: "different",
              slug: "different_eye",
              display_name: "另一概念",
            },
          },
        ],
      },
    }),
  );
  const first = page.waitForResponse(
    (res) => new URL(res.url()).pathname === "/api/assets",
  );
  await page.goto("http://127.0.0.1:8880/#token=browser-test-session");
  const [asset] = (await (await first).json()).items;
  await page.route("**/api/assets?*", (route) => {
    const query = new URL(route.request().url()).searchParams;
    const text = query.get("filter_query");
    if (!text) return route.continue();
    if (text === 'tag:"赤瞳"' && aliasRevision > 1)
      return route.fulfill({
        status: 400,
        json: { error: { code: "UNKNOWN_CONCEPT" } },
      });
    if (text === 'tag:"红眼"')
      return route.fulfill({
        status: 400,
        json: { error: { code: "AMBIGUOUS_ALIAS" } },
      });
    const empty = text === 'canonical:"different_eye"';
    const concept = empty ? "different" : "eye";
    expect([
      'tag:"赤瞳"',
      'tag:"红眼睛"',
      'tag:"crimson"',
      'raw_tag:"红眼睛"',
      'canonical:"red_eyes"',
      'canonical:"different_eye"',
    ]).toContain(text);
    return route.fulfill({
      json: {
        items:
          empty || text === 'raw_tag:"红眼睛"'
            ? []
            : [
                {
                  ...asset,
                  matched_evidence: [
                    {
                      origin: "MODEL",
                      source_id: "wd",
                      concept_id: "eye",
                      raw_tag: "red_eyes",
                    },
                    {
                      origin: "MODEL",
                      source_id: "pix",
                      concept_id: "other",
                      raw_tag: "red_eyes",
                    },
                  ],
                },
              ],
        projection_version: "projection",
        source_set_id: "set",
        next_cursor: null,
        canonical_text: empty
          ? "canonical:different_eye"
          : "canonical:red_eyes",
        resolved_refs: [concept],
        ...(text.startsWith("tag:")
          ? { tag_aliases_revision: aliasRevision }
          : {}),
      },
    });
  });
  const form = page.getByRole("form", { name: "按标签搜图" });
  const input = form.getByRole("textbox");
  const cards = page.locator("button[data-asset-id]");
  const search = async (text: string) => {
    await input.fill(text);
    await form.getByRole("button", { name: "搜图", exact: true }).click();
  };
  await search("赤瞳");
  await expect(cards).toHaveCount(1);
  await expect(cards.locator(".gallery-model")).toHaveText(["WD"]);
  aliasRevision = 2;
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(
    page.getByText("「赤瞳」没有已登记的标签名或别名。"),
  ).toBeVisible();
  await expect(cards).toHaveCount(0);
  await search("红眼");
  await expect(
    page.getByText("「红眼」对应多个标签，请选择一个。"),
  ).toBeVisible();
  await expect(cards).toHaveCount(0);
  await page.getByRole("button", { name: "另一概念 (different_eye)" }).click();
  await expect(page.getByText("没有匹配标签 红眼 的图片。")).toBeVisible();
  await search("红眼");
  await page.getByRole("button", { name: "红眼睛 (red_eyes)" }).click();
  await expect(cards).toHaveCount(1);
  await expect(cards.locator(".gallery-model")).toHaveText(["WD"]);
  await search("红眼睛");
  await expect(cards).toHaveCount(1);
  await form
    .getByRole("combobox", { name: "标签搜索方式" })
    .selectOption("raw");
  await search("红眼睛");
  await expect(page.getByText("没有匹配标签 红眼睛 的图片。")).toBeVisible();
  await form
    .getByRole("combobox", { name: "标签搜索方式" })
    .selectOption("name");
  await search("crimson");
  await expect(cards.locator(".gallery-model")).toHaveText(["WD"]);
});
