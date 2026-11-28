import { test, expect } from "@playwright/test";
const base = "http://127.0.0.1:8880",
  headers = { Authorization: "Bearer browser-test-session" };
async function prepare(page: any, mapped = false) {
  const get = async (path: string) => {
    const r = await page.request.get(base + path, { headers });
    expect(r.ok(), await r.text()).toBeTruthy();
    return r.json();
  };
  const post = async (path: string, data: object) => {
    const r = await page.request.post(base + path, {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data,
    });
    expect(r.ok(), await r.text()).toBeTruthy();
    return r.json();
  };
  const assets = (await get("/api/assets")).items,
    models = (await get("/api/tags/predictors")).items.slice(0, 2);
  expect(models).toHaveLength(2);
  const namespace = "d4_" + crypto.randomUUID().replaceAll("-", "");
  const concept = mapped
    ? await post("/api/tags/concepts", {
        canonical_name: namespace,
        slug: namespace,
        type: "general",
        aliases: [],
      })
    : null;
  await post("/api/tags/vocabularies", {
    version: namespace,
    namespace,
    label_manifest_hash: models[0].label_manifest_hash,
    mappings: concept ? { "1": concept.concept_id } : {},
  });
  const profiles = [];
  for (const m of models) {
    const p = await post("/api/tags/prediction-profiles", {
      tagger_fingerprint: m.fingerprint,
      vocabulary_pack_version: namespace,
      policy: {
        thresholds: { general: 0.5 },
        enabled_categories: ["general"],
        mutual_exclusions: [],
        margin: 0,
      },
    });
    profiles.push(p);
    const selection = await post("/api/tags/predictions/preview-selection", {
      profile_id: p.profile_id,
      asset_ids: assets.map((a: any) => a.asset_id),
      include_hidden: false,
    });
    const run = await post("/api/tags/prediction-runs", {
      profile_id: p.profile_id,
      selection_id: selection.selection_id,
      expected_catalog_revision: selection.catalog_revision,
    });
    await expect
      .poll(async () => (await get("/api/jobs/" + run.job_id)).state)
      .toBe("SUCCEEDED");
  }
  const set = await post("/api/tags/source-sets", {
    format_version: 1,
    aggregation_version: 1,
    conflict_groups: [],
    members: profiles.map((p) => ({
      source_id: p.model_source_id,
      profile_id: p.profile_id,
    })),
  });
  const publish = async () => {
    const s = await post(`/api/tags/source-sets/${set.source_set_id}/preview`, {
      asset_ids: assets.map((a: any) => a.asset_id),
    });
    const r = await post(
      `/api/tags/source-sets/${set.source_set_id}/activate`,
      {
        selection_id: s.selection_id,
        expected_activation_revision: s.activation_revision,
        expected_projection_id: s.expected_projection_id,
      },
    );
    await expect
      .poll(async () => (await get("/api/jobs/" + r.job_id)).state)
      .toBe("SUCCEEDED");
  };
  return { get, post, profiles, assets, set, publish };
}
async function selectProfiles(page: any, profiles: any[]) {
  const panel = page.getByRole("region", { name: "模型对比与反馈" });
  await panel.getByLabel("右侧模型", { exact: true }).selectOption("");
  await panel
    .getByLabel("左侧模型", { exact: true })
    .selectOption(profiles[0].profile_id);
  await panel
    .getByLabel("右侧模型", { exact: true })
    .selectOption(profiles[1].profile_id);
  await expect(panel.locator(".review-columns article")).toHaveCount(2);
  return panel;
}

test("D4 formal source publication and shared ALL query use one collection", async ({
  page,
}) => {
  const { set, assets, get, profiles } = await prepare(page);
  await page.goto(base + "/sources#token=browser-test-session");
  const panel = page.getByRole("region", { name: "模型来源管理" });
  for (const profile of profiles) {
    await panel
      .locator(`select:has(option[value="${profile.profile_id}"])`)
      .selectOption(profile.profile_id);
  }
  await panel
    .getByRole("button", { name: "登记来源集合草案", exact: true })
    .click();
  await expect(panel.getByLabel("目标来源集合")).toHaveValue(set.source_set_id);
  await panel.getByLabel("目标来源集合").selectOption(set.source_set_id);
  await panel.getByRole("button", { name: "预览目标集合覆盖" }).click();
  await expect(
    panel.getByText(new RegExp(`已就绪 ${assets.length * 2} 对`)),
  ).toBeVisible();
  await panel
    .getByRole("button", { name: "共同发布此来源集合", exact: true })
    .click();
  await expect(
    panel.getByText("投影已发布，当前指针已核对。", { exact: true }),
  ).toBeVisible({ timeout: 15000 });
  expect((await get("/api/tags/source-set-state")).active_source_set_id).toBe(
    set.source_set_id,
  );
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBeTruthy();
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(
    base + `/review/${assets[0].asset_id}#token=browser-test-session`,
  );
  const comparison = await selectProfiles(page, profiles);
  await expect(comparison.getByText(/当前已发布 2 个模型来源/)).toBeVisible();
  await page.goto(base + "/search#token=browser-test-session");
  const searchPanel = page.getByRole("region", { name: "视觉搜索" });
  await searchPanel.getByLabel("模型支持条件").selectOption("ALL");
  await expect(page.getByLabel("搜索标签范围")).toHaveValue("PREDICTED");
  await page
    .getByLabel("搜索硬筛选条件", { exact: true })
    .fill("raw_tag:test_shape");
  const sent = page.waitForRequest(
    (r) => r.url().endsWith("/api/search/hybrid") && r.method() === "POST",
  );
  await page.getByRole("button", { name: "搜索", exact: true }).click();
  expect((await sent).postDataJSON()).toMatchObject({
    query_schema_version: 3,
    label_scope: "PREDICTED",
    prediction_scope: {
      selection: "ALL_ACTIVE",
      support: "ALL",
      source_ids: [],
    },
  });
  await expect(searchPanel.locator(".asset")).toHaveCount(assets.length);
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBeTruthy();
});

test("D4 lost source correction restores once and leaves the other source untouched", async ({
  page,
}) => {
  const { profiles, assets, get } = await prepare(page);
  await page.goto(
    base + `/review/${assets[0].asset_id}#token=browser-test-session`,
  );
  const panel = await selectProfiles(page, profiles);
  await page.route(
    "**/api/tags/corrections/v2",
    async (route) => {
      if (route.request().method() === "POST") {
        await route.fetch();
        await route.abort("failed");
      } else await route.continue();
    },
    { times: 1 },
  );
  await panel
    .locator(".review-columns article")
    .first()
    .getByRole("button", { name: /这个不对/ })
    .click();
  await expect(
    panel.getByRole("button", { name: "查证保存状态" }),
  ).toBeVisible();
  page.on("dialog", (d) => d.accept());
  await page.goto("about:blank");
  await page.goto(
    base + `/review/${assets[0].asset_id}#token=browser-test-session`,
  );
  await panel.getByRole("button", { name: "查证保存状态" }).click();
  const left = panel.locator(".review-columns article").first(),
    right = panel.locator(".review-columns article").last();
  await expect(
    left.getByRole("button", { name: /撤销这个反馈/ }),
  ).toBeEnabled();
  await expect(right.getByRole("button", { name: /这个不对/ })).toBeEnabled();
  const rows = (
    await get(
      `/api/tags/corrections/v2?asset_id=${assets[0].asset_id}&limit=200`,
    )
  ).items.filter((e: any) => e.expected_profile_id === profiles[0].profile_id);
  expect(rows).toHaveLength(1);
  expect(rows[0].model_source_id).toBe(profiles[0].model_source_id);
  await left.getByRole("button", { name: /撤销这个反馈/ }).click();
  await expect(left.getByRole("button", { name: /这个不对/ })).toBeEnabled();
  await expect(left.getByRole("button", { name: /这个不对/ })).toBeFocused();
});

test("D4 album explicitly saves version two and retains its source selection", async ({
  page,
}) => {
  const { publish, get } = await prepare(page);
  await publish();
  await page.goto(base + "/albums#token=browser-test-session");
  const albumPanel = page.getByRole("region", { name: "智能相册" });
  await page.getByLabel("相册名称", { exact: true }).fill("D4 source album");
  await page.getByLabel("相册条件", { exact: true }).fill("raw_tag:test_shape");
  await albumPanel.getByLabel("模型支持条件").selectOption("ALL");
  await albumPanel
    .getByRole("button", { name: "预览相册规则", exact: true })
    .click();
  const save = albumPanel.getByRole("button", {
    name: "保存相册规则",
    exact: true,
  });
  await expect(save).toBeEnabled();
  await save.click();
  await expect
    .poll(async () =>
      (await get("/api/albums")).items.some(
        (a: any) => a.name === "D4 source album",
      ),
    )
    .toBeTruthy();
  const album = (await get("/api/albums")).items.find(
    (a: any) => a.name === "D4 source album",
  );
  expect(album.definition).toMatchObject({
    version: 2,
    query_schema_version: 3,
    label_scope: "PREDICTED",
    prediction_scope: { support: "ALL", selection: "ALL_ACTIVE" },
  });
  await page.goto(
    base + `/albums/${album.album_id}#token=browser-test-session`,
  );
  await expect(albumPanel.getByLabel("模型支持条件")).toHaveValue("ALL");
});

test("D4 lost publication response restores its original receipt without a second switch", async ({
  page,
}) => {
  const { set, get } = await prepare(page);
  const before = (await get("/api/tags/source-set-state")).activation_revision;
  await page.goto(base + "/sources#token=browser-test-session");
  const panel = page.getByRole("region", { name: "模型来源管理" });
  await panel.getByLabel("目标来源集合").selectOption(set.source_set_id);
  await panel.getByRole("button", { name: "预览目标集合覆盖" }).click();
  await page.route(
    `**/api/tags/source-sets/${set.source_set_id}/activate`,
    async (route) => {
      await route.fetch();
      await route.abort("failed");
    },
    { times: 1 },
  );
  await panel
    .getByRole("button", { name: "共同发布此来源集合", exact: true })
    .click();
  await expect(
    panel.getByRole("button", { name: "查证来源操作" }),
  ).toBeVisible();
  page.on("dialog", (d) => d.accept());
  await page.goto("about:blank");
  await page.goto(base + "/sources#token=browser-test-session");
  await panel.getByRole("button", { name: "查证来源操作" }).click();
  await expect(
    panel.getByText("投影已发布，当前指针已核对。", { exact: true }),
  ).toBeVisible();
  expect((await get("/api/tags/source-set-state")).activation_revision).toBe(
    before + 1,
  );
});

test("D4 acknowledged publication remains saved when job reading fails", async ({
  page,
}) => {
  const { set } = await prepare(page);
  await page.goto(base + "/sources#token=browser-test-session");
  const panel = page.getByRole("region", { name: "模型来源管理" });
  await panel.getByLabel("目标来源集合").selectOption(set.source_set_id);
  await panel.getByRole("button", { name: "预览目标集合覆盖" }).click();
  await page.route("**/api/jobs/*", (route) =>
    route.fulfill({
      status: 503,
      contentType: "application/json",
      body: JSON.stringify({
        error: {
          code: "SYNTHETIC_READ_FAILURE",
          message: "synthetic read unavailable",
        },
      }),
    }),
  );
  await panel
    .getByRole("button", { name: "共同发布此来源集合", exact: true })
    .click();
  await expect(
    panel.getByText("操作已保存，但后续读取失败；请刷新状态，勿重复发布。", {
      exact: true,
    }),
  ).toBeVisible();
  await expect(
    panel.getByRole("button", { name: "共同发布此来源集合", exact: true }),
  ).toHaveCount(0);
  await page.unroute("**/api/jobs/*");
  await expect(
    panel.getByText("投影已发布，当前指针已核对。", { exact: true }),
  ).toBeVisible();
});

test("D4 two tabs submitting the same source revision cannot overwrite each other", async ({
  page,
  context,
}) => {
  const { profiles, assets, get } = await prepare(page);
  const url = base + `/review/${assets[0].asset_id}#token=browser-test-session`;
  await page.goto(url);
  const first = await selectProfiles(page, profiles);
  const secondPage = await context.newPage();
  await secondPage.goto(url);
  const second = await selectProfiles(secondPage, profiles);
  const a = first
    .locator(".review-columns article")
    .first()
    .getByRole("button", { name: /这个不对/ });
  const b = second
    .locator(".review-columns article")
    .first()
    .getByRole("button", { name: /这个不对/ });
  await expect(a).toBeEnabled();
  await expect(b).toBeEnabled();
  const responses = [
    page.waitForResponse(
      (r) =>
        r.url().endsWith("/api/tags/corrections/v2") &&
        r.request().method() === "POST",
    ),
    secondPage.waitForResponse(
      (r) =>
        r.url().endsWith("/api/tags/corrections/v2") &&
        r.request().method() === "POST",
    ),
  ];
  // Dispatch against both already-read views without an OS focus refresh replacing either snapshot.
  await Promise.all([a.dispatchEvent("click"), b.dispatchEvent("click")]);
  expect((await Promise.all(responses)).map((r) => r.status()).sort()).toEqual([
    200, 409,
  ]);
  const events = (
    await get(
      `/api/tags/corrections/v2?asset_id=${assets[0].asset_id}&limit=200`,
    )
  ).items;
  expect(
    events.filter((e: any) => e.expected_profile_id === profiles[0].profile_id),
  ).toHaveLength(1);
  await secondPage.close();
});

test("D4 global and source retractions retain the other scope and explain the action", async ({
  page,
}) => {
  const { profiles, assets } = await prepare(page, true);
  await page.goto(
    base + `/review/${assets[0].asset_id}#token=browser-test-session`,
  );
  const panel = await selectProfiles(page, profiles);
  const left = panel.locator(".review-columns article").first();
  const messages: string[] = [];
  page.on("dialog", async (dialog) => {
    messages.push(dialog.message());
    await dialog.accept();
  });
  await left.getByText("全局概念纠错", { exact: true }).click();
  await left.getByRole("button", { name: "所有模型都不应提供此概念" }).click();
  await expect(left.getByText(/当前抑制范围：GLOBAL；/)).toBeVisible();
  await left.getByRole("button", { name: /这个不对/ }).click();
  await expect(left.getByText(/当前抑制范围：GLOBAL、SOURCE/)).toBeVisible();
  await left.getByRole("button", { name: /撤销这个反馈/ }).click();
  await expect(left.getByText(/当前抑制范围：GLOBAL；/)).toBeVisible();
  await left.getByText("全局概念纠错", { exact: true }).click();
  await left.getByRole("button", { name: "撤销全局抑制" }).click();
  expect(messages.at(-1)).toContain("撤销");
  await expect(left.getByText(/当前抑制范围/)).toHaveCount(0);
});

test("D4 source revocation exclusion restoration and archive stay explicit", async ({
  page,
}) => {
  const { profiles, get, publish } = await prepare(page);
  await publish();
  const registry = (await get("/api/tags/model-sources")).items;
  const removed = registry.find(
    (s: any) => s.source_id === profiles[0].model_source_id,
  );
  await page.goto(base + "/sources#token=browser-test-session");
  const panel = page.getByRole("region", { name: "模型来源管理" });
  const card = panel
    .getByRole("heading", { name: removed.display_name, exact: true })
    .locator("..");
  for (const profile of profiles) {
    await panel
      .locator(`select:has(option[value="${profile.profile_id}"])`)
      .selectOption(profile.profile_id);
  }
  await panel.getByRole("button", { name: "登记来源集合草案" }).click();
  page.on("dialog", (d) => d.accept());
  await card.getByRole("button", { name: "撤销来源信任", exact: true }).click();
  await expect(card.getByText(/REVOKED/)).toBeVisible();
  expect((await get("/api/tags/source-set-state")).valid).toBe(false);
  // A revoked source remains visible, but must be removable from the draft without restoring trust.
  await card.locator("select").selectOption("");
  await panel
    .locator(`select:has(option[value="${profiles[1].profile_id}"])`)
    .selectOption(profiles[1].profile_id);
  await panel.getByRole("button", { name: "登记来源集合草案" }).click();
  await panel.getByRole("button", { name: "预览目标集合覆盖" }).click();
  await panel
    .getByRole("button", { name: "共同发布此来源集合", exact: true })
    .click();
  await expect(
    panel.getByText("投影已发布，当前指针已核对。", { exact: true }),
  ).toBeVisible();
  expect((await get("/api/tags/source-set-state")).members).toHaveLength(1);
  await card.getByRole("button", { name: "恢复来源信任", exact: true }).click();
  await expect(card.getByText(/AVAILABLE/)).toBeVisible();
  expect((await get("/api/tags/source-set-state")).members).toHaveLength(1);
  await card.getByRole("button", { name: "归档来源", exact: true }).click();
  await expect(card.getByText(/ARCHIVED/)).toBeVisible();
  await card.getByRole("button", { name: "恢复来源信任", exact: true }).click();
  await expect(card.getByText(/AVAILABLE/)).toBeVisible();
});

test("D4 compute disable plus cancelled group and build resume original inputs", async ({
  page,
}) => {
  const { set, get, post } = await prepare(page);
  const before = (await get("/api/tags/source-set-state")).active_source_set_id;
  await post("/api/__fixture/control", { paused: true, vision_tagger: false });
  try {
    await page.goto(base + "/sources#token=browser-test-session");
    const panel = page.getByRole("region", { name: "模型来源管理" });
    await panel.getByLabel("目标来源集合").selectOption(set.source_set_id);
    await panel.getByRole("button", { name: "预览目标集合覆盖" }).click();
    await panel.getByRole("button", { name: "为固定范围计算所有来源" }).click();
    await expect(
      panel.getByRole("button", { name: "重试原来源操作" }),
    ).toBeVisible();
    await post("/api/__fixture/control", { vision_tagger: true });
    await panel.getByRole("button", { name: "重试原来源操作" }).click();
    await expect(panel.getByText(/共同预测 QUEUED/)).toBeVisible();
    await panel.getByRole("button", { name: "取消共同预测" }).click();
    await expect(panel.getByText(/共同预测 CANCELLED/)).toBeVisible();
    await panel.getByRole("button", { name: "重试未成功来源" }).click();
    await post("/api/__fixture/control", { paused: false });
    await expect(panel.getByText(/共同预测 SUCCEEDED/)).toBeVisible({
      timeout: 15000,
    });
    expect((await get("/api/tags/source-set-state")).active_source_set_id).toBe(
      before,
    );
    await post("/api/__fixture/control", { paused: true });
    await panel.getByRole("button", { name: "预览目标集合覆盖" }).click();
    await panel
      .getByRole("button", { name: "共同发布此来源集合", exact: true })
      .click();
    await panel.getByRole("button", { name: "取消投影构建" }).click();
    await panel.getByRole("button", { name: "重试原构建" }).click();
    await post("/api/__fixture/control", { paused: false });
    await expect(
      panel.getByText("投影已发布，当前指针已核对。", { exact: true }),
    ).toBeVisible({ timeout: 15000 });
    expect((await get("/api/tags/source-set-state")).active_source_set_id).toBe(
      set.source_set_id,
    );
  } finally {
    await post("/api/__fixture/control", {
      paused: false,
      vision_tagger: true,
    });
  }
});

test("D4 taxonomy disable fails closed and explicit refresh restores controls", async ({
  page,
}) => {
  const { set, post } = await prepare(page);
  await page.goto(base + "/sources#token=browser-test-session");
  const panel = page.getByRole("region", { name: "模型来源管理" });
  await panel.getByLabel("目标来源集合").selectOption(set.source_set_id);
  await post("/api/__fixture/control", { taxonomy: false });
  try {
    await panel.getByRole("button", { name: "刷新来源状态" }).click();
    await expect(panel.getByText(/状态待刷新/)).toBeVisible();
    await expect(
      panel.getByRole("button", { name: "预览目标集合覆盖" }),
    ).toBeDisabled();
  } finally {
    await post("/api/__fixture/control", { taxonomy: true });
  }
  await panel.getByRole("button", { name: "刷新来源状态" }).click();
  await expect(
    panel.getByRole("button", { name: "预览目标集合覆盖" }),
  ).toBeEnabled();
  await expect(panel.getByRole("alert")).toHaveCount(0);
});
