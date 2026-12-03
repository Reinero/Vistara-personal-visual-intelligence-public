"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium, expect} = require(require.resolve("@playwright/test", {
    paths: [path.resolve(__dirname, "../apps/web")],
}));

async function main() {
    const {url, token, epoch} = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
    const browser = await chromium.launch();
    try {
        const page = await browser.newPage({viewport: {width: 1380, height: 820}});
        const clientErrors = [];
        page.on("pageerror", error => clientErrors.push(error.message));
        const navigate = name => page.getByRole("navigation", {name:"主导航"}).getByRole("button", {name, exact:true}).click();
        const launch = await fetch(url + "/api/runtime/ui-ticket", {
            method: "POST",
            headers: {Authorization: "Bearer " + token, "Content-Type": "application/json"},
            body: JSON.stringify({epoch}),
        });
        assert.equal(launch.status, 201);
        await page.goto(url + "/session#ticket=" + (await launch.json()).ticket);
        const tile = page.locator(".pvi-library-tile").first();
        await expect(tile.locator("img")).toBeVisible();
        await expect(tile.locator(".vistara-tile-caption")).toHaveCount(0);
        await navigate("标签");
        await tile.hover();
        await expect(tile.locator(".vistara-tile-caption")).toBeHidden();
        const drawer = page.getByRole("complementary", {name:"属性与人物筛选"});
        await expect(drawer).toBeVisible();
        await page.getByRole("button", {name:"收起筛选面板"}).click();
        await expect(drawer).toBeHidden();
        await page.getByRole("button", {name:"筛选", exact:true}).click();
        await drawer.getByRole("button", {name:"PNG", exact:true}).click();
        await drawer.getByRole("button", {name:"应用筛选"}).click();
        await expect(page.getByRole("button", {name:"移除文件格式"})).toBeVisible();
        await page.getByRole("button", {name:"详情列表", exact:true}).click();
        await expect(page.locator(".pvi-library-grid")).toHaveClass(/vistara-detail-list/);
        await expect(tile.locator(".vistara-tile-caption")).toBeVisible();
        await expect(tile.locator(".vistara-tile-caption small")).toContainText("×");
        await page.getByRole("button", {name:"扫描范围", exact:true}).click();
        await expect(page.getByRole("dialog", {name:"标签扫描控制台"})).toBeVisible();
        await page.getByRole("dialog", {name:"标签扫描控制台"}).getByRole("button", {name:"关闭", exact:true}).click();
        await page.getByRole("button", {name:"查看词表"}).click();
        await expect(page.getByRole("heading", {name:"模型词表"})).toBeVisible();
        await page.getByRole("button", {name:"关闭", exact:true}).click();

        await navigate("我的");
        await expect(page.getByRole("heading", {name:"还没有收藏任何图片"})).toBeVisible();
        await page.setViewportSize({width:390, height:740});
        await page.reload();
        await expect(page.getByRole("heading", {name:"还没有收藏任何图片"})).toBeVisible();
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
        await page.setViewportSize({width:1380, height:820});
        await page.reload();
        await page.getByRole("button", {name:"新建精选集"}).click();
        await page.getByRole("textbox", {name:"精选集名称"}).fill("浏览器精选");
        await page.getByRole("button", {name:"创建", exact:true}).click();
        await expect(page.getByRole("heading", {name:"这个精选集还没有图片"})).toBeVisible();
        await page.getByRole("button", {name:"浏览图库", exact:true}).click();
        await tile.click();
        await expect(page.locator(".post-content img").first()).toBeVisible();
        await page.getByRole("button", {name:"收藏图片"}).click();
        await expect(page.getByRole("button", {name:"取消收藏"})).toBeVisible();
        await page.getByRole("button", {name:"5 星", exact:true}).click();
        await expect(page.getByRole("button", {name:"5 星", exact:true})).toHaveAttribute("aria-pressed", "true");
        await page.getByRole("button", {name:"加入精选集"}).click();
        const assign = page.getByRole("dialog", {name:"加入精选集"});
        await assign.getByRole("button", {name:"浏览器精选", exact:true}).click();
        await expect(page.getByText("已加入「浏览器精选」", {exact:true})).toBeVisible({timeout: 25000});
        await navigate("我的");
        const mineNav = page.getByRole("navigation", {name:"我的空间导航"});
        await mineNav.getByRole("button", {name:"我的收藏", exact:true}).click();
        await expect(tile).toBeVisible();
        await page.getByRole("region", {name:"个人精选集"}).getByRole("button", {name:"浏览器精选", exact:true}).click();
        await expect(tile).toBeVisible();
        await expect(page.getByRole("heading", {name:"浏览器精选", exact:true})).toBeVisible();
        await mineNav.getByRole("button", {name:"已评分图片", exact:true}).click();
        await expect(page.getByRole("group", {name:"星级筛选"}).getByRole("button", {name:"5 星 · 1"})).toBeVisible();
        const rating = page.locator(".vistara-inline-rating").first();
        const originalRating = await rating.elementHandle();
        const originalUrl = page.url();
        await rating.getByRole("button", {name:"1 星", exact:true}).click();
        await expect(rating.getByRole("button", {name:"1 星", exact:true})).toHaveAttribute("aria-pressed", "true");
        await expect(rating.getByRole("button", {name:"5 星", exact:true})).toHaveText("☆");
        assert.equal(page.url(), originalUrl);
        assert.ok(await originalRating.evaluate(node => node.isConnected));
        await rating.getByRole("button", {name:"5 星", exact:true}).click();
        await expect(rating.getByRole("button", {name:"5 星", exact:true})).toHaveAttribute("aria-pressed", "true");
        assert.ok(await originalRating.evaluate(node => node.isConnected));
        await page.getByRole("group", {name:"星级筛选"}).getByRole("button", {name:"4 星 · 0"}).click();
        await expect(page.getByRole("heading", {name:"这个星级还没有图片"})).toBeVisible();
        await mineNav.getByRole("button", {name:"评分历史", exact:true}).click();
        await expect(page.locator(".vistara-history-date").first()).toBeVisible();
        await expect(page.locator(".vistara-history-entry").first()).toContainText("★ → ★★★★★");
        await expect(page.locator(".vistara-history-entry").filter({hasText:"未评分 → ★★★★★"})).toBeVisible();
        await page.setViewportSize({width:390, height:740});
        await page.reload();
        await expect(page.locator(".vistara-history-entry").first()).toBeVisible();
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
        assert.deepEqual(clientErrors, []);
        console.log("Tag drawer, scan and dictionary entry points, favorite, rating, curated album and 390px history passed.");
    } finally {
        await browser.close();
    }
}

main().catch(error => { console.error(error.message); process.exitCode = 1; });
