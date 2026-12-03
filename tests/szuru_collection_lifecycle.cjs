/* Browser smoke test against two isolated stores started with python . */
const path = require("node:path");
const fs = require("node:fs");
const assert = require("node:assert/strict");
const {chromium, expect} = require(require.resolve("@playwright/test", {
    paths: [path.resolve(__dirname, "../apps/web")],
}));

async function run(browser, root, kind, reopen) {
    const location = path.join(root, kind);
    const session = JSON.parse(fs.readFileSync(path.join(location, "data/runtime/session.json")));
    const page = await browser.newPage({viewport: {width: 1320, height: 800}});
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    const get = async url => (await (await page.request.get(session.url + url)).json());
    const settings = () => page.getByRole("link", {name: "合集", exact: true}).click();
    const home = () => page.getByRole("link", {name: "Vistara-pvi", exact: true}).click();
    const list = async () => (await get("/api/pvi/libraries")).items;
    const open = async () => {
        const launch = await fetch(session.url + "/api/runtime/ui-ticket", {
            method: "POST",
            headers: {Authorization: "Bearer " + session.token, "Content-Type": "application/json"},
            body: JSON.stringify({epoch: session.epoch}),
        });
        assert.equal(launch.status, 201);
        await page.goto(session.url + "/session#ticket=" + (await launch.json()).ticket);
        await settings();
    };
    await open();
    const before = await list();
    if (reopen) {
        await expect(page.getByRole("region", {name: "最近合集操作"})).toContainText("入库已完成");
        assert.deepEqual(before.map(row => row.name).sort(), [kind === "remove" ? "A" : "P", "Q"]);
        await home();
        await page.getByRole("button", {name: "人物", exact: true}).click();
        const people = await get("/api/pvi/people");
        assert.equal(people.groups.find(group => group.saved).items.length, kind === "takeover" ? 2 : 1);
        await page.close();
        return {kind, reopened: true, receipts: true};
    }
    const original = before.find(row => row.name === "A");
    assert.ok(original);
    if (kind === "remove") {
        const stopped = page.locator(".collection-row").filter({hasText:"B（已停用）"});
        await stopped.getByRole("button", {name:"移除", exact:true}).click();
        const stoppedPreview = page.getByRole("dialog", {name:"移除合集"});
        await expect(stoppedPreview).toContainText("已停用");
        await stoppedPreview.getByRole("button", {name:"确认移除合集"}).click();
        await expect(stoppedPreview).not.toBeVisible();
        await expect(page.getByRole("region", {name: "最近合集操作"})).toContainText("移除已完成");
        await expect(stopped).toHaveCount(0);
        assert.ok(fs.existsSync(path.join(location,"P","B","b.png")));
        const row = page.locator(".collection-row").filter({hasText: path.join(location, "P", "A")}).first();
        await row.getByRole("button", {name: "移除", exact: true}).click();
        const dialog = page.getByRole("dialog", {name: "移除合集"});
        await expect(dialog).toContainText("独占 1 张，共享 1 张");
        await dialog.getByRole("button", {name: "取消", exact: true}).click();
        assert.equal((await list()).length, before.length);
        await row.getByRole("button", {name: "移除", exact: true}).click();
        await expect(dialog).toBeVisible();
        await page.screenshot({path: path.join(root, "remove-preview.png")});
        await dialog.getByRole("button", {name: "确认移除合集"}).click();
        await expect.poll(async () => (await list()).some(row => row.id === original.id)).toBe(false);
        await page.getByLabel("合集目录").fill(path.join(location, "P", "A"));
    } else {
        await page.getByLabel("合集目录").fill(path.join(location, "P"));
    }
    await page.getByRole("button", {name: "添加合集", exact: true}).and(page.locator("button:not([aria-pressed])")).click();
    const title = kind === "remove" ? "添加合集" : "接管子合集";
    const dialog = page.getByRole("dialog", {name: title});
    if (kind === "takeover") {
        await expect(dialog).toContainText("已停用");
        await expect(dialog).toContainText("登记 2 个");
        await page.screenshot({path: path.join(root, "takeover-preview.png")});
        await page.setViewportSize({width: 390, height: 844});
        assert(await dialog.evaluate(node => node.scrollWidth <= node.clientWidth));
        await page.screenshot({path: path.join(root, "takeover-preview-390.png")});
        await page.setViewportSize({width: 1320, height: 800});
    }
    if (kind === "takeover") {
        let dropped = false;
        await page.route("**/api/pvi/workstation", async route => {
            if (dropped || route.request().postDataJSON().action !== "collection_confirm") {
                await route.continue();
                return;
            }
            const response = await route.fetch();
            assert.equal(response.status(), 200);
            dropped = true;
            await route.abort("connectionreset");
        });
    }
    await dialog.getByRole("button", {name: "确认" + title}).click();
    await expect(page.getByRole("region", {name: "最近合集操作"})).toContainText("入库已完成");
    await page.reload();
    await expect(page.getByRole("region", {name: "最近合集操作"})).toContainText("入库已完成");
    const after = await list();
    const added = after.find(row => row.name === (kind === "takeover" ? "P" : "A"));
    assert.ok(added && added.id !== original.id);
    if (kind === "takeover") {
        await page.getByLabel("合集目录").fill(path.join(location, "P", "B"));
        await page.getByRole("button", {name: "添加合集", exact: true}).and(page.locator("button:not([aria-pressed])")).click();
        await page.getByRole("dialog", {name: "属于现有合集"}).getByRole("link", {name: "在 Home 查看"}).click();
        await expect.poll(() => JSON.parse(new URL(page.url()).searchParams.get("state") || "{}").directory).toBe("B");
    } else {
        await home();
    }
    await page.getByRole("button", {name: "人物", exact: true}).click();
    const people = await get("/api/pvi/people");
    assert.equal(people.groups.find(group => group.saved).items.length, kind === "takeover" ? 2 : 1);
    await page.getByRole("button", {name: /测试双成员组/}).click();
    await page.screenshot({path: path.join(root, kind + "-home.png")});
    assert.deepEqual(errors, []);
    await page.close();
    return {kind, activeRoots: after.map(x => x.name), manualMembers: people.groups.find(x => x.saved).items.length};
}

(async () => {
    const browser = await chromium.launch();
    try {
        const results = [];
        for (const kind of ["remove", "takeover"]) results.push(await run(browser, process.argv[2], kind, process.argv[3] === "reopen"));
        console.log(JSON.stringify(results));
    } finally {
        await browser.close();
    }
})().catch(error => {console.error(error); process.exitCode = 1;});
