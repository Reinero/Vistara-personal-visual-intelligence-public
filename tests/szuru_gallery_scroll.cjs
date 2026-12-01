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
            if (back === "button") await page.locator(".pvi-return").click();
            else await page.goBack();
            await expect(tile).toBeFocused();
            await expect.poll(async () => Math.abs((await tile.boundingBox()).y - top)).toBeLessThan(3);
            await expect.poll(async () => {
                await cdp.send("HeapProfiler.collectGarbage");
                return page.evaluate(() => Boolean(window.detachedViewer.deref()));
            }).toBe(false);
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
        await page.getByRole("navigation",{name:"主导航"}).getByRole("button",{name:"标签",exact:true}).click();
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
