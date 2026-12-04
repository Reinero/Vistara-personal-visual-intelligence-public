const fs = require("node:fs");
const assert = require("node:assert/strict");
const path = require("node:path");
const {chromium, expect} = require(require.resolve("@playwright/test", {
    paths: [path.resolve(__dirname, "../apps/web")],
}));

async function main() {
    const {url, token, epoch} = JSON.parse(fs.readFileSync(process.argv[2]));
    const browser = await chromium.launch();
    try {
        const page = await browser.newPage({viewport: {width: 1200, height: 720}});
        const cdp = await page.context().newCDPSession(page);
        let transientFailure = false, validating = false;
        await page.route("**/api/pvi/library-items?*", async route => {
            const state = JSON.parse(new URL(route.request().url()).searchParams.get("state") || "{}");
            if (!state.offset && !validating) {
                validating = true;
                await route.fulfill({status: 503, json: {code: "TAG_PROJECTION_VALIDATING"}});
            } else if (state.offset === 42 && !transientFailure) {
                transientFailure = true;
                await route.fulfill({status: 503, json: {description: "临时测试错误"}});
            } else {
                await route.continue();
            }
        });
        const launch = await fetch(url + "/api/runtime/ui-ticket", {
            method: "POST",
            headers: {Authorization: "Bearer " + token, "Content-Type": "application/json"},
            body: JSON.stringify({epoch}),
        });
        assert.equal(launch.status, 201);
        await page.goto(url + "/session#ticket=" + (await launch.json()).ticket);
        const tiles = page.locator(".pvi-library-tile");
        await expect(tiles).toHaveCount(42);
        const size = page.getByRole("slider", {name: "缩略图大小"});
        const rail = page.locator(".pvi-library-rail");
        const width = async target => (await target.boundingBox()).width;
        const original = await width(tiles.first());
        const railWidth = await width(rail);
        await tiles.first().hover();
        await page.keyboard.down("Control");
        for (let i = 0; i < 8; i++) await page.mouse.wheel(0, -120);
        await page.keyboard.up("Control");
        await expect.poll(() => width(tiles.first())).toBeGreaterThan(original);
        assert.equal(await width(rail), railWidth);
        const saved = await size.inputValue();
        await page.reload();
        await expect(size).toHaveValue(saved);
        await expect(tiles).toHaveCount(42);
        await tiles.last().scrollIntoViewIfNeeded();
        const batch = offset => page.locator('.pvi-tile-batch[data-offset="' + offset + '"]');
        await batch(42).waitFor();
        await batch(42).scrollIntoViewIfNeeded();
        await batch(42).locator(".pvi-library-tile").last().scrollIntoViewIfNeeded();
        await batch(84).waitFor();
        const ids = [];
        for (const offset of [0, 42, 84]) {
            await batch(offset).scrollIntoViewIfNeeded();
            const cards = batch(offset).locator(".pvi-library-tile");
            await expect(cards).toHaveCount(offset === 84 ? 8 : 42);
            await cards.first().scrollIntoViewIfNeeded();
            await expect.poll(() => cards.first().locator("img").evaluate(img => img.naturalWidth)).toBeGreaterThan(0);
            ids.push(...await cards.evaluateAll(nodes => nodes.map(node => node.dataset.assetId)));
        }
        assert.equal(new Set(ids).size, 92);
        assert.equal(transientFailure, true);
        assert.equal(validating, true);
        await expect(page.getByRole("button", {name: "继续加载图片"})).toBeHidden();
        await expect(page.getByRole("button", {name: "下一页", exact:true})).toHaveCount(0);
        const mode = name => page.getByRole("group", {name:"预览布局"}).getByRole("button", {name});
        await mode("原图比例").click();
        const widths = await tiles.evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().width));
        assert.ok(Math.max(...widths) > 1.5 * Math.min(...widths));
        await page.reload();
        await expect(mode("原图比例")).toHaveAttribute("aria-pressed", "true");
        await expect(tiles).toHaveCount(42);
        await tiles.last().scrollIntoViewIfNeeded();
        await batch(42).waitFor();
        await batch(42).scrollIntoViewIfNeeded();
        const id = await batch(42).locator(".pvi-library-tile").nth(30).getAttribute("data-asset-id");
        const tile = page.locator('[data-asset-id="' + id + '"].pvi-library-tile');
        for (const back of ["button","history"]) {
            await tile.evaluate(n => n.scrollIntoView({block:"center"}));
            const top = (await tile.boundingBox()).y;
            await tile.click();
            await page.locator(".pvi-return").waitFor();
            await page.evaluate(() => { window.detachedViewer = new WeakRef(document.querySelector(".vistara-detail")); });
            let releaseEarlier;
            const holdEarlier = new Promise(resolve => { releaseEarlier = resolve; });
            let earlierRequested = false;
            let expectedTop = top;
            const gate = async route => {
                const params = new URL(route.request().url()).searchParams;
                const state = JSON.parse(params.get("state") || "{}");
                if (state.offset === 0 && !params.has("resume")) {
                    earlierRequested = true;
                    await holdEarlier;
                }
                await route.continue();
            };
            await page.route("**/api/pvi/library-items?*", gate);
            try {
                if (back === "button") await page.locator(".pvi-return").click();
                else await page.goBack();
                await expect(tile).toBeFocused();
                await expect.poll(async () => Math.abs((await tile.boundingBox()).y - top)).toBeLessThanOrEqual(2);
                await expect.poll(() => earlierRequested).toBe(true);
                if (back === "history") {
                    await page.evaluate(() => window.scrollBy(0, 40));
                    expectedTop = (await tile.boundingBox()).y;
                    assert.ok(Math.abs(expectedTop - top) > 2);
                }
            } finally {
                releaseEarlier();
                await page.unroute("**/api/pvi/library-items?*", gate);
            }
            await expect(batch(0)).toBeAttached();
            await expect.poll(async () => Math.abs((await tile.boundingBox()).y - expectedTop)).toBeLessThanOrEqual(2);
            await expect.poll(async () => {
                await cdp.send("HeapProfiler.collectGarbage");
                return page.evaluate(() => Boolean(window.detachedViewer.deref()));
            }).toBe(false);
        }
        for (const back of ["button", "history"]) {
            for (const kind of ["missing", "empty", "legacy"]) {
                const original = tiles.nth(3);
                const originalId = await original.getAttribute("data-asset-id");
                await original.click();
                await page.locator(".pvi-return").waitFor();
                let fallbackId;
                const missing = async route => {
                    if (!new URL(route.request().url()).searchParams.has("resume")) return route.continue();
                    const response = await route.fetch();
                    const reply = await response.json();
                    reply.items = kind === "empty" ? [] : reply.items.filter(item => item.id !== originalId);
                    fallbackId = reply.items[0] && reply.items[0].id;
                    if (kind === "empty") reply.total_count = 0;
                    if (kind === "legacy") delete reply.resume_found;
                    else reply.resume_found = false;
                    await route.fulfill({response, json: reply});
                };
                await page.route("**/api/pvi/library-items?*", missing);
                try {
                    if (back === "button") await page.locator(".pvi-return").click();
                    else await page.goBack();
                    const status = page.locator(".pvi-library-status");
                    await expect(status).toContainText(kind === "legacy" ? "未能定位到原图" : "原图已不在当前结果中");
                    if (kind === "empty") {
                        await expect(status).toContainText("当前没有匹配图片");
                        await expect(status).toBeFocused();
                    } else {
                        await expect(status).toContainText("已定位到本页第一张图片");
                        await expect(page.locator(".pvi-library-tile[data-asset-id=\"" + fallbackId + "\"]")).toBeFocused();
                    }
                } finally {
                    await page.unroute("**/api/pvi/library-items?*", missing);
                }
                await page.reload();
                await expect(tiles.first()).toBeVisible();
            }
        }
        const ordering = page.locator(".vistara-gallery-order");
        const use = label => ordering.getByRole("checkbox", {name:"使用"+label+"排序", exact:true});
        await ordering.locator("summary").click();
        for (const field of ["路径", "格式", "修改日期"]) {
            await use(field).click();
            await expect(use(field)).toBeChecked();
        }
        await expect(ordering.locator(".vistara-order-priority").filter({hasText:/^[123]$/})).toHaveText(["1", "2", "3"]);
        await expect(use("名称")).toBeDisabled();
        await ordering.getByRole("button", {name:/^修改日期 ↓/}).click();
        await expect(ordering.getByRole("button", {name:/^修改日期 ↑/})).toBeVisible();
        const ranked = ordering.locator(".vistara-order-option[data-priority]");
        await use("修改日期").dragTo(use("路径"));
        await expect(ranked.nth(0)).toContainText("修改日期");
        await expect(ranked.nth(1)).toContainText("路径");
        await expect(ranked.nth(2)).toContainText("格式");
        await expect(ranked.nth(0).locator("[data-direction]")).toHaveAttribute("data-direction", "asc");
        await expect(ranked.nth(1).locator("[data-direction]")).toHaveAttribute("data-direction", "desc");
        await expect(ranked.nth(2).locator("[data-direction]")).toHaveAttribute("data-direction", "desc");
        await use("修改日期").press("Alt+ArrowDown");
        await expect(ranked.nth(1)).toContainText("修改日期");
        await expect(ranked.nth(1).locator("[data-direction]")).toHaveAttribute("data-direction", "asc");
        await page.getByRole("combobox", {name:"分组", exact:true}).selectOption("format");
        const groups = page.locator(".vistara-gallery-group");
        const png = groups.getByRole("button", {name:"PNG", exact:true});
        await expect(png).toBeVisible();
        await png.click();
        await expect(png).toHaveAttribute("aria-expanded", "false");
        await expect(groups.locator(".vistara-gallery-group-images").first()).toBeHidden();
        await png.click();
        await expect(png).toHaveAttribute("aria-expanded", "true");
        await expect(groups.locator(".pvi-library-tile").first()).toBeVisible();
        await page.getByRole("combobox", {name:"分组", exact:true}).selectOption("people");
        await expect(groups.getByRole("button", {name:"测试双成员组", exact:true})).toBeVisible();
        await page.getByRole("combobox", {name:"分组", exact:true}).selectOption("none");
        await expect(groups).toHaveCount(0);
        await page.getByRole("combobox", {name:"分组", exact:true}).selectOption("format");
        await page.getByRole("button",{name:"A",exact:true}).click();
        await expect(page.getByRole("combobox",{name:"分组",exact:true})).toHaveValue("format");
        const peopleRequests = [];
        const capturePeople = request => {
            if (new URL(request.url()).pathname.startsWith("/api/pvi/people")) peopleRequests.push(request.url());
        };
        page.on("request", capturePeople);
        await page.getByRole("navigation",{name:"主导航"}).getByRole("button",{name:"标签",exact:true}).click();
        const peopleFilter = page.locator("details.vistara-filter-card");
        await expect(peopleFilter.locator("summary")).toBeVisible();
        await expect(page.getByRole("button",{name:"应用筛选",exact:true})).toBeEnabled();
        assert.deepEqual(peopleRequests, []);
        const groupRequests = [];
        let nextAttempts = 0, firstGroupReply, releaseStale;
        const staleHold = new Promise(resolve => { releaseStale = resolve; });
        const requestPattern = "**/api/pvi/people-groups?*";
        const groupGate = async route => {
            const params = new URL(route.request().url()).searchParams;
            const cursor = params.get("cursor");
            groupRequests.push(cursor || "first");
            if (cursor === "next" && ++nextAttempts === 1) {
                return route.fulfill({status:503, json:{description:"临时不可用"}});
            }
            if (cursor === "stale") {
                await staleHold;
                return route.fulfill({status:409, json:{code:"PEOPLE_GROUP_CURSOR_STALE"}});
            }
            if (cursor === "next") {
                return route.fulfill({json:{...firstGroupReply,
                    groups:[{key:"trial", name:"续页测试组", count:2}], next_cursor:"stale"}});
            }
            const response = await route.fetch();
            const reply = await response.json();
            if (groupRequests.includes("stale")) {
                reply.version += "-changed";
                reply.next_cursor = null;
            } else {
                reply.next_cursor = "next";
                firstGroupReply = reply;
            }
            await route.fulfill({response, json:reply});
        };
        await page.route(requestPattern, groupGate);
        // Drive the actual continuation observer on demand, independent of fixture height.
        await page.evaluate(() => {
            const probeStyle = document.createElement("style");
            probeStyle.textContent = ".vistara-filter-people {min-height:2000px}";
            document.head.append(probeStyle);
        });
        const groupsReply = page.waitForResponse(r => new URL(r.url()).pathname === "/api/pvi/people-groups");
        await peopleFilter.locator("summary").click();
        const response = await groupsReply;
        assert.equal(response.status(), 200);
        const payload = await response.json();
        assert.ok(payload.groups.length <= 24 && payload.groups.every(group => !("items" in group)));
        await expect(peopleFilter.getByRole("button", {name:/测试双成员组/})).toBeVisible();
        const selectedGroup = peopleFilter.getByRole("button", {name:/测试双成员组/});
        const apply = page.getByRole("button",{name:"应用筛选",exact:true});
        const retryGroups = peopleFilter.getByRole("button",{name:"重试加载人物组"});
        const continuation = peopleFilter.locator(".vistara-scroll-sentinel");
        await selectedGroup.click();
        await expect(apply).toBeEnabled();
        await continuation.evaluate(node => node.scrollIntoView({block:"nearest"}));
        await expect(retryGroups).toBeVisible();
        await expect(selectedGroup).toHaveAttribute("aria-pressed", "true");
        await expect(apply).toBeEnabled();
        assert.deepEqual(groupRequests, ["first","next"]);
        await retryGroups.evaluate(button => { button.click(); button.click(); });
        await expect(peopleFilter.getByRole("button",{name:/续页测试组/})).toBeAttached();
        assert.deepEqual(groupRequests.slice(0,3), ["first","next","next"]);
        if (!groupRequests.includes("stale")) await continuation.evaluate(node => node.scrollIntoView({block:"nearest"}));
        releaseStale();
        await expect(peopleFilter.getByText(/人物分组已变化/)).toBeVisible();
        await expect(apply).toBeDisabled();
        assert.deepEqual(groupRequests, ["first","next","next","stale","first"]);
        await peopleFilter.getByRole("button",{name:"全部人物",exact:true}).click();
        await expect(apply).toBeEnabled();
        await page.unroute(requestPattern, groupGate);
        let releaseOldPage, oldAttempts = 0;
        const oldPageHold = new Promise(resolve => { releaseOldPage = resolve; });
        const searchGate = async route => {
            const params = new URL(route.request().url()).searchParams;
            if (params.get("cursor") === "old-next") {
                if (++oldAttempts === 1) return route.fulfill({status:503, json:{description:"临时不可用"}});
                await oldPageHold;
                await route.fulfill({json:{...payload, groups:[{key:"late", name:"迟到组", count:1}], next_cursor:null}})
                    .catch(() => {}); // The browser can close the aborted request before fulfillment.
                return;
            }
            const oldSearch = params.get("q") === "旧词";
            const groups = [{key:oldSearch ? "old" : "new", name:oldSearch ? "旧搜索组" : "新搜索组", count:1}];
            await route.fulfill({json:{...payload, groups, next_cursor:oldSearch ? "old-next" : null}});
        };
        await page.route(requestPattern, searchGate);
        const searchGroups = peopleFilter.getByRole("searchbox",{name:"查找人物组"});
        try {
            await searchGroups.fill("旧词");
            await expect(peopleFilter.locator("[data-group='old']")).toBeAttached();
            await continuation.evaluate(node => node.scrollIntoView({block:"nearest"}));
            await retryGroups.click();
            await expect.poll(() => oldAttempts).toBe(2);
            await searchGroups.fill("新词");
            await expect(peopleFilter.getByRole("button",{name:/新搜索组/})).toBeAttached();
            releaseOldPage();
            await expect(peopleFilter.locator("[data-group]")).toHaveCount(1);
            await expect(peopleFilter.locator("[data-group='late']")).toHaveCount(0);
        } finally {
            releaseOldPage();
            await page.unroute(requestPattern, searchGate);
        }

        page.off("request", capturePeople);
        await expect(page.getByRole("combobox",{name:"分组",exact:true})).toHaveValue("format");
        await page.getByRole("navigation",{name:"主导航"}).getByRole("button",{name:"人物",exact:true}).click();
        await page.getByRole("button",{name:"原图浏览",exact:true}).click();
        await expect(page.getByRole("combobox",{name:"分组",exact:true})).toHaveValue("format");
        await expect(page.locator(".people-photo-wall .vistara-gallery-group")).toHaveCount(1);
        await page.locator(".people-tree [data-group='saved']").click();
        await expect(page.getByRole("combobox",{name:"分组",exact:true})).toHaveValue("format");
        await expect(page.locator(".people-photo-wall .people-photo-tile")).toHaveCount(2);
        const peopleOrder = page.locator(".people-photo-order .vistara-gallery-order");
        await peopleOrder.locator("summary").click();
        const rank = peopleOrder.locator(".vistara-order-priority").filter({hasText:/^1$/});
        await expect(rank).toHaveCSS("border-top-width","1px");
        const up = await peopleOrder.locator("[data-direction=asc]").evaluate(node=>getComputedStyle(node).color);
        const down = await peopleOrder.locator("[data-direction=desc]").first().evaluate(node=>getComputedStyle(node).color);
        assert.notEqual(up,down);
        await peopleOrder.locator("summary").click();
        await page.locator(".people-photo-wall .people-photo-tile").first().dblclick();
        await expect(page.locator(".vistara-detail-film img")).toHaveCount(2);
        const favorite = page.getByRole("button",{name:"收藏图片",exact:true});
        await favorite.click();
        await expect(page.getByRole("button",{name:"取消收藏",exact:true})).toBeVisible();
        await page.getByRole("navigation",{name:"主导航"}).getByRole("button",{name:"我的",exact:true}).click();
        await expect(page.getByRole("combobox",{name:"分组",exact:true})).toHaveValue("format");
        await expect(page.locator(".vistara-gallery-group").getByRole("button",{name:"PNG",exact:true})).toBeVisible();
        await expect(page.locator(".vistara-gallery-group .pvi-library-tile")).toHaveCount(1);
        const power = page.getByRole("button", {name:"关闭 Vistara-pvi 服务"});
        page.once("dialog", d => d.dismiss());
        await power.click();
        await expect(power).toBeEnabled();
        page.once("dialog", d => d.accept());
        await power.click();
        await expect(page.getByText("Vistara-pvi 服务已断开。", {exact:false})).toBeVisible({timeout:45000});
        await expect.poll(() => fs.existsSync(process.argv[2]), {timeout:45000}).toBe(false);
        console.log("92 assets, two layouts, detail and browser back, graceful service shutdown passed");
    } finally {
        await browser.close();
    }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
