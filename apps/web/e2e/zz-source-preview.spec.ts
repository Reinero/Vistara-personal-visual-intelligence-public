import { ensureSyntheticSourcePublished } from "./synthetic-source-fixture";
import { test, expect, type Page } from "@playwright/test";
const base = "http://127.0.0.1:8880",
  headers = { Authorization: "Bearer browser-test-session" };
async function prepareConcept(page: Page) {
  await ensureSyntheticSourcePublished(page);
  const post = async (path: string, data: object) => {
    const response = await page.request.post(base + path, {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data,
    });
    expect(response.ok(), await response.text()).toBeTruthy();
    return response.json();
  };
  const slug = "preview_" + crypto.randomUUID().replaceAll("-", "");
  const concept = await post("/api/tags/concepts", {
    canonical_name: "来源初始化合成概念",
    slug,
    type: "general",
  });
  const assets = await (
    await page.request.get(base + "/api/assets", { headers })
  ).json();
  for (const asset of assets.items)
    await post("/api/tags/corrections", {
      asset_id: asset.asset_id,
      target_key: { concept_id: concept.concept_id },
      action: "ADD_CONFIRMED",
      expected_target_revision: 0,
    });
  await expect
    .poll(
      async () =>
        (
          await (
            await page.request.get(base + "/api/tags/projection-state", {
              headers,
            })
          ).json()
        ).current,
    )
    .toBe(true);
  return slug;
}

test("source discovery cannot silently discard the first smart-album preview", async ({
  page,
}) => {
  const slug = await prepareConcept(page);
  let releaseSources!: () => void,
    releasePreview!: () => void,
    reached!: () => void;
  const sources = new Promise<void>((resolve) => {
    releaseSources = resolve;
  });
  const preview = new Promise<void>((resolve) => {
    releasePreview = resolve;
  });
  const captured = new Promise<void>((resolve) => {
    reached = resolve;
  });
  let previewCount = -1,
    queryVersion = -1;
  await page.route("**/api/tags/source-set-state", async (route) => {
    const response = await route.fetch();
    await sources;
    await route.fulfill({ response });
  });
  await page.route("**/api/albums/preview", async (route) => {
    queryVersion = route.request().postDataJSON()
      .definition.query_schema_version;
    const response = await route.fetch(),
      data = await response.json();
    previewCount = data.count;
    reached();
    await preview;
    await route.fulfill({ json: data });
  });
  try {
    await page.goto(base + "/albums#token=browser-test-session");
    const panel = page.getByRole("region", { name: "智能相册" });
    await panel.getByLabel("相册名称", { exact: true }).fill("首次预览不丢失");
    await panel
      .getByLabel("相册条件", { exact: true })
      .fill("canonical:" + slug);
    await panel
      .getByLabel("相册标签范围", { exact: true })
      .selectOption("CONFIRMED");
    // Baseline reproduced the original failure here: this button was enabled,
    // schema v2 returned count=6, then late source discovery changed modern=true
    // and silently discarded that successful response. Preserve both network gates
    // and the final count assertion; the corrected UI waits before sending anything.
    await expect(
      panel.getByRole("button", { name: "预览相册规则", exact: true }),
    ).toBeDisabled();
    expect(queryVersion).toBe(-1);
    releaseSources();
    await expect(
      panel.getByRole("group", { name: "模型来源范围", exact: true }),
    ).toBeVisible();
    await expect(
      panel.getByRole("button", { name: "预览相册规则", exact: true }),
    ).toBeEnabled();
    await panel
      .getByRole("button", { name: "预览相册规则", exact: true })
      .click();
    await captured;
    expect(queryVersion).toBe(3);
    expect(previewCount).toBe(6);
    releasePreview();
    await expect(
      panel.getByRole("button", { name: "预览相册规则", exact: true }),
    ).toBeEnabled();
    await expect(panel.getByText(/预览匹配 6 张/)).toBeVisible();
  } finally {
    releaseSources();
    releasePreview();
  }
});

test("smart-album source read failure keeps the draft and supports an explicit retry", async ({
  page,
}) => {
  const slug = await prepareConcept(page);
  await page.route("**/api/tags/source-set-state", (route) =>
    route.fulfill({
      status: 503,
      json: {
        error: {
          code: "SYNTHETIC_SOURCE_FAILURE",
          message: "合成来源读取故障",
        },
      },
    }),
  );
  await page.goto(base + "/albums#token=browser-test-session");
  const panel = page.getByRole("region", { name: "智能相册" });
  await panel
    .getByLabel("相册名称", { exact: true })
    .fill("来源重读保留的草稿");
  await panel.getByLabel("相册条件", { exact: true }).fill("canonical:" + slug);
  await panel
    .getByLabel("相册标签范围", { exact: true })
    .selectOption("CONFIRMED");
  await expect(
    panel.getByText("模型来源状态读取失败", { exact: false }),
  ).toBeVisible();
  await expect(
    panel.getByRole("button", { name: "预览相册规则", exact: true }),
  ).toBeDisabled();
  await page.unroute("**/api/tags/source-set-state");
  await panel
    .getByRole("button", { name: "重读模型来源状态", exact: true })
    .click();
  await expect(
    panel.getByRole("button", { name: "预览相册规则", exact: true }),
  ).toBeEnabled();
  await expect(panel.getByLabel("相册名称", { exact: true })).toHaveValue(
    "来源重读保留的草稿",
  );
  await expect(panel.getByLabel("相册条件", { exact: true })).toHaveValue(
    "canonical:" + slug,
  );
  await panel
    .getByRole("button", { name: "预览相册规则", exact: true })
    .click();
  await expect(panel.getByText(/预览匹配 6 张/)).toBeVisible();
});

for (const unsupportedStatus of [404, 405]) {
  test(`source HTTP ${unsupportedStatus} and registered legacy single profiles retain legacy query semantics`, async ({
    page,
  }) => {
    const slug = await prepareConcept(page);
    await page.route("**/api/tags/source-set-state", (route) =>
      route.fulfill({
        status: unsupportedStatus,
        json: { error: { code: "NOT_FOUND", message: "legacy service" } },
      }),
    );
    await page.route("**/api/tags/model-sources?*", (route) =>
      route.fulfill({
        status: unsupportedStatus,
        json: { error: { code: "NOT_FOUND", message: "legacy service" } },
      }),
    );
    let version = -1;
    await page.route("**/api/albums/preview", async (route) => {
      version = route.request().postDataJSON().definition.query_schema_version;
      await route.continue();
    });
    await page.goto(base + "/albums#token=browser-test-session");
    const panel = page.getByRole("region", { name: "智能相册" });
    await panel.getByLabel("相册名称", { exact: true }).fill("旧服务兼容草稿");
    await panel
      .getByLabel("相册条件", { exact: true })
      .fill("canonical:" + slug);
    await expect(
      panel.getByText("当前服务使用旧单来源兼容查询。", { exact: true }),
    ).toBeVisible();
    await panel
      .getByRole("button", { name: "预览相册规则", exact: true })
      .click();
    await expect(panel.getByText(/预览匹配 6 张/)).toBeVisible();
    expect(version).toBe(2);
    // A supported discovery endpoint describing an existing legacy profile must
    // also stay on v2; it is not equivalent to a new, empty multi-source library.
    await page.unroute("**/api/tags/source-set-state");
    await page.unroute("**/api/tags/model-sources?*");
    await page.route("**/api/tags/source-set-state", async (route) => {
      const response = await route.fetch(),
        data = await response.json();
      data.projection_format = "LEGACY_SINGLE_PROFILE";
      data.members = [
        {
          source_id: "synthetic-legacy-source",
          profile_id: "synthetic-legacy-profile",
        },
      ];
      await route.fulfill({ json: data });
    });
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(
      panel.getByText("当前服务使用旧单来源兼容查询。", { exact: true }),
    ).toHaveCount(0);
    await panel
      .getByLabel("相册名称", { exact: true })
      .fill("已有单profile兼容草稿");
    await expect(
      panel.getByRole("button", { name: "预览相册规则", exact: true }),
    ).toBeEnabled();
    version = -1;
    await panel
      .getByRole("button", { name: "预览相册规则", exact: true })
      .click();
    await expect(panel.getByText(/预览匹配 6 张/)).toBeVisible();
    expect(version).toBe(2);
  });
}
