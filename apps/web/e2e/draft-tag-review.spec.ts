import { test, expect } from "@playwright/test";
const base = "http://127.0.0.1:8880";
const headers = { Authorization: "Bearer browser-test-session" };

test("draft comparison corrects its namespace without activation and discards late pages", async ({
  page,
}) => {
  async function get(path: string) {
    const r = await page.request.get(base + path, { headers });
    expect(r.ok()).toBeTruthy();
    return r.json();
  }
  async function post(path: string, data: object) {
    const r = await page.request.post(base + path, {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data,
    });
    expect(r.ok(), await r.text()).toBeTruthy();
    return r.json();
  }
  const before = await get("/api/tags/projection-state");
  const asset = (await get("/api/assets")).items.at(-1);
  const model = (await get("/api/tags/predictors")).items[0];
  const profiles = [];
  const prefix = "draft_" + crypto.randomUUID().replaceAll("-", "");
  for (const suffix of ["a", "b"]) {
    const ns = prefix + suffix;
    await post("/api/tags/vocabularies", {
      version: ns,
      namespace: ns,
      label_manifest_hash: model.label_manifest_hash,
      mappings: {},
    });
    const p = await post("/api/tags/prediction-profiles", {
      tagger_fingerprint: model.fingerprint,
      vocabulary_pack_version: ns,
      policy: {
        thresholds: { general: 0.5 },
        enabled_categories: ["general"],
        mutual_exclusions: [],
        margin: 0,
      },
    });
    profiles.push(p);
    const sel = await post("/api/tags/predictions/preview-selection", {
      profile_id: p.profile_id,
      asset_ids: [asset.asset_id],
      include_hidden: false,
    });
    const run = await post("/api/tags/prediction-runs", {
      selection_id: sel.selection_id,
      profile_id: p.profile_id,
      expected_catalog_revision: sel.catalog_revision,
    });
    await expect
      .poll(async () => (await get("/api/jobs/" + run.job_id)).state)
      .toBe("SUCCEEDED");
  }
  let release!: () => void;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  let pageRequested = false;
  await page.route(`**/api/assets/${asset.asset_id}/tags?**`, async (route) => {
    const url = new URL(route.request().url());
    if (url.searchParams.get("profile_id") !== profiles[0].profile_id)
      return route.continue();
    if (url.searchParams.has("cursor")) {
      pageRequested = true;
      await held;
      return route.fulfill({
        json: {
          predicted: [
            {
              label_id: "late",
              name: "STALE_ONLY",
              category: "general",
              score: 1,
            },
          ],
          next_cursor: null,
        },
      });
    }
    const response = await route.fetch();
    const data = await response.json();
    await route.fulfill({
      response,
      json: { ...data, next_cursor: "late-page" },
    });
  });
  await page.goto(base + `/tags/${asset.asset_id}#token=browser-test-session`);
  const select = page.getByLabel("对比模型草案（不发布）");
  await select.selectOption(profiles[0].profile_id);
  const wrong = page.getByRole("button", {
    name: "这个标签不对：test_shape",
    exact: true,
  });
  await expect(wrong).toBeEnabled();
  await page.getByRole("button", { name: "更多预测标签", exact: true }).click();
  await expect.poll(() => pageRequested).toBeTruthy();
  await select.selectOption(profiles[1].profile_id);
  await expect(wrong).toBeEnabled();
  release();
  await expect(page.getByText("STALE_ONLY", { exact: false })).toHaveCount(0);
  await wrong.click();
  await expect(select).toHaveValue(profiles[1].profile_id);
  let saved:
    | { event_id: string; target_key: { namespace?: string }; action: string }
    | undefined;
  await expect
    .poll(async () => {
      saved = (
        await get(`/api/tags/corrections?asset_id=${asset.asset_id}`)
      ).items.find(
        (e: { target_key: { namespace?: string }; action: string }) =>
          e.target_key.namespace === prefix + "b" &&
          e.action === "SUPPRESS_PREDICTION",
      );
      return !!saved;
    })
    .toBeTruthy();
  await page
    .getByRole("button", {
      name: "撤销纠错 " + saved!.event_id.slice(0, 8),
      exact: true,
    })
    .click();
  await expect
    .poll(async () =>
      (
        await get(`/api/tags/corrections?asset_id=${asset.asset_id}`)
      ).items.some(
        (e: { target_event_id: string; action: string }) =>
          e.action === "RETRACT" && e.target_event_id === saved!.event_id,
      ),
    )
    .toBeTruthy();
  expect((await get("/api/tags/projection-state")).profile_id).toBe(
    before.profile_id,
  );
});
