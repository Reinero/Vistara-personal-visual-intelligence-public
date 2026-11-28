import { test, expect } from "@playwright/test";

const auth = { Authorization: "Bearer browser-test-session" };
const unknown = "00000000-0000-0000-0000-000000000001";

test("entry wizard selects the registered folder but waits for explicit preflight", async ({
  page,
}) => {
  const response = await page.request.get("/api/libraries", { headers: auth });
  expect(response.ok()).toBe(true);
  const library = (await response.json()).items.find(
    (l: { enabled: boolean }) => l.enabled,
  );
  let writes = 0;
  page.on("request", (request) => {
    if (
      request.method() === "POST" &&
      /\/api\/ingest\/(preparations|batches)(\/|$)/.test(
        new URL(request.url()).pathname,
      )
    )
      writes++;
  });
  await page.goto(
    "/imports?library_id=" +
      library.library_id +
      "&path=private-text#token=browser-test-session",
  );
  await expect(page.getByLabel("导入图库", { exact: true })).toHaveValue(
    library.library_id,
  );
  await expect(page.getByText(/尚未开始预检、入库或打标/)).toBeVisible();
  await expect(
    page.getByLabel("包含子目录", { exact: true }),
  ).not.toBeChecked();
  await expect(
    page.getByRole("button", { name: "预检所选范围", exact: true }),
  ).toBeEnabled();
  expect(new URL(page.url()).search).toBe("?library_id=" + library.library_id);
  expect(new URL(page.url()).hash).toBe("");
  expect(writes).toBe(0);
  const submitted = page.waitForRequest(
    (request) =>
      request.method() === "POST" &&
      new URL(request.url()).pathname === "/api/ingest/preparations",
  );
  await page.getByRole("button", { name: "预检所选范围", exact: true }).click();
  const body = (await submitted).postDataJSON();
  expect(body.library_id).toBe(library.library_id);
  expect(body.selection.include).toEqual([
    { relative_path: "", kind: "DIRECTORY", recursive: false },
  ]);
  await expect(
    page.getByRole("heading", { name: "持久预检 · 预检完成，待解码验证" }),
  ).toBeVisible();
  expect(writes).toBe(1);
});

test("unknown handoff library cannot prepare or silently select another library", async ({
  page,
}) => {
  let writes = 0;
  page.on("request", (request) => {
    if (
      request.method() === "POST" &&
      /\/api\/ingest\/(preparations|batches)(\/|$)/.test(
        new URL(request.url()).pathname,
      )
    )
      writes++;
  });
  await page.goto(
    "/imports?library_id=" + unknown + "#token=browser-test-session",
  );
  await expect(page.getByLabel("导入图库", { exact: true })).toHaveValue("");
  await expect(page.getByText(/启动入口选择的图库当前不可用/)).toBeVisible();
  await expect(
    page.getByRole("button", { name: "预检所选范围", exact: true }),
  ).toBeDisabled();
  expect(writes).toBe(0);
});

test("a disabled handoff library stays unselected instead of browsing its directory", async ({
  page,
}) => {
  const response = await page.request.get("/api/libraries", { headers: auth });
  const library = (await response.json()).items[0];
  let browsed = 0;
  page.on("request", (request) => {
    if (
      new URL(request.url()).pathname ===
      "/api/libraries/" + library.library_id + "/browse"
    )
      browsed++;
  });
  await page.route("**/api/libraries", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    body.items = body.items.map(
      (l: { library_id: string; enabled: boolean }) =>
        l.library_id === library.library_id ? { ...l, enabled: false } : l,
    );
    return route.fulfill({ response, json: body });
  });
  await page.goto(
    "/imports?library_id=" + library.library_id + "#token=browser-test-session",
  );
  await expect(page.getByText(/启动入口选择的图库已停用/)).toBeVisible();
  await expect(page.getByLabel("导入图库", { exact: true })).toHaveValue("");
  await expect(
    page.getByRole("button", { name: "预检所选范围", exact: true }),
  ).toBeDisabled();
  expect(browsed).toBe(0);
});

test("launcher handoff never overwrites an unresolved original preparation", async ({
  page,
}) => {
  const response = await page.request.get("/api/libraries", { headers: auth });
  const library = (await response.json()).items[0];
  await page.addInitScript(() => {
    sessionStorage.setItem(
      "pvi.pending",
      JSON.stringify({
        method: "POST",
        path: "/api/ingest/preparations",
        idempotency_key: "synthetic-entry-original-key",
        request_hash: "synthetic-original-hash",
      }),
    );
    sessionStorage.setItem(
      "pvi.import.pending",
      JSON.stringify({ path: "/api/ingest/preparations" }),
    );
  });
  await page.goto(
    "/imports?library_id=" + library.library_id + "#token=browser-test-session",
  );
  await expect(
    page.getByRole("heading", { name: "提交结果待确认" }),
  ).toBeVisible();
  await expect(page.getByLabel("导入图库", { exact: true })).toHaveValue("");
  await expect(page.getByText(/尚未开始预检、入库或打标/)).toHaveCount(0);
  expect(
    await page.evaluate(
      () => JSON.parse(sessionStorage.getItem("pvi.pending")!).idempotency_key,
    ),
  ).toBe("synthetic-entry-original-key");
});
