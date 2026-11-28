import { expect, type Page } from "@playwright/test";

/** Same public prediction/publication lifecycle as D4, scoped to its synthetic server.
 * Smart-album EFFECTIVE tests must not depend on another spec having published first.
 */
export async function ensureSyntheticSourcePublished(page: Page) {
  const base = "http://127.0.0.1:8880";
  const headers = { Authorization: "Bearer browser-test-session" };
  async function get<T>(path: string): Promise<T> {
    const response = await page.request.get(base + path, { headers });
    expect(response.ok(), await response.text()).toBeTruthy();
    return response.json();
  }
  async function post<T>(path: string, data: object): Promise<T> {
    const response = await page.request.post(base + path, {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data,
    });
    expect(response.ok(), await response.text()).toBeTruthy();
    return response.json();
  }
  const state = await get<{
    active_source_set_id: string | null;
    valid: boolean;
  }>("/api/tags/source-set-state");
  if (state.active_source_set_id && state.valid) return;
  const model = (
    await get<{
      items: { fingerprint: string; label_manifest_hash: string }[];
    }>("/api/tags/predictors")
  ).items[0];
  expect(model).toBeTruthy();
  const assets = (
    await get<{ items: { asset_id: string }[] }>("/api/assets")
  ).items.map((asset) => asset.asset_id);
  const version = "album_fixture_" + crypto.randomUUID().replaceAll("-", "");
  await post("/api/tags/vocabularies", {
    version,
    namespace: version,
    label_manifest_hash: model.label_manifest_hash,
    mappings: {},
  });
  const profile = await post<{ profile_id: string; model_source_id: string }>(
    "/api/tags/prediction-profiles",
    {
      tagger_fingerprint: model.fingerprint,
      vocabulary_pack_version: version,
      policy: {
        thresholds: { general: 0.5 },
        enabled_categories: ["general"],
        mutual_exclusions: [],
        margin: 0,
      },
    },
  );
  const selection = await post<{
    selection_id: string;
    catalog_revision: number;
  }>("/api/tags/predictions/preview-selection", {
    profile_id: profile.profile_id,
    asset_ids: assets,
    include_hidden: false,
  });
  const run = await post<{ job_id: string }>("/api/tags/prediction-runs", {
    profile_id: profile.profile_id,
    selection_id: selection.selection_id,
    expected_catalog_revision: selection.catalog_revision,
  });
  await expect
    .poll(
      async () =>
        (await get<{ state: string }>("/api/jobs/" + run.job_id)).state,
      { timeout: 15000 },
    )
    .toBe("SUCCEEDED");
  const sourceSet = await post<{ source_set_id: string }>(
    "/api/tags/source-sets",
    {
      format_version: 1,
      aggregation_version: 1,
      conflict_groups: [],
      members: [
        { source_id: profile.model_source_id, profile_id: profile.profile_id },
      ],
    },
  );
  const preview = await post<{
    selection_id: string;
    activation_revision: number;
    expected_projection_id: string | null;
  }>(`/api/tags/source-sets/${sourceSet.source_set_id}/preview`, {
    asset_ids: assets,
  });
  const publication = await post<{ job_id: string }>(
    `/api/tags/source-sets/${sourceSet.source_set_id}/activate`,
    {
      selection_id: preview.selection_id,
      expected_activation_revision: preview.activation_revision,
      expected_projection_id: preview.expected_projection_id,
    },
  );
  await expect
    .poll(
      async () =>
        (await get<{ state: string }>("/api/jobs/" + publication.job_id)).state,
      { timeout: 15000 },
    )
    .toBe("SUCCEEDED");
  const published = await get<{
    active_source_set_id: string | null;
    valid: boolean;
  }>("/api/tags/source-set-state");
  expect(published.active_source_set_id).toBe(sourceSet.source_set_id);
  expect(published.valid).toBe(true);
}
