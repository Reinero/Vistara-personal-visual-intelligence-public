"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium, expect} = require(require.resolve("@playwright/test", {
    paths: [path.resolve(__dirname, "../apps/web")],
}));

async function main() {
    const {url, token} = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
    const browser = await chromium.launch();
    try {
        const page = await browser.newPage({viewport: {width: 1280, height: 800}});
        const errors = [];
        page.on("pageerror", error => errors.push(error.message));
        await page.goto(url + "/#token=" + token);
        let seenRequest, releaseRequest;
        const requested = new Promise(resolve => { seenRequest = resolve; });
        const released = new Promise(resolve => { releaseRequest = resolve; });
        await page.route(target => target.pathname === "/api/pvi/people", async route => {
            seenRequest();
            await released;
            await route.continue();
        }, {times: 1});
        await page.getByRole("button", {name: "人物", exact: true}).click();
        await requested;
        await page.getByRole("button", {name: "人脸视图", exact: true}).click();
        releaseRequest();
        const faces = page.locator(".people-wall button[data-face]");
        const card = page.locator(".people-face-hover");
        const input = card.getByRole("combobox");
        const insideFrame = () => card.evaluate(node => {
            const frame = node.getBoundingClientRect();
            return [...node.querySelectorAll("form, input, button")].filter(control => !control.hidden).every(control => {
                const box = control.getBoundingClientRect();
                return box.left >= frame.left && box.right <= frame.right &&
                    box.top >= frame.top && box.bottom <= frame.bottom;
            });
        });
        await expect(faces.first()).toBeVisible();
        const first = await faces.first().boundingBox();
        await page.mouse.move(first.x + first.width / 2, first.y + first.height / 2);
        await expect(card).toBeVisible();
        await expect(card.locator(".people-face-ext")).toHaveText("PNG");
        assert.ok(await insideFrame());
        await input.fill("浏览器验收人物");
        await card.getByRole("button", {name: "确认归类", exact: true}).click();
        await expect(card).toBeHidden();
        await expect(faces.first()).toContainText("浏览器验收人物");

        await faces.last().focus();
        await page.keyboard.press("F2");
        await expect(input).toBeFocused();
        await input.fill("浏览器验收人物");
        await input.press("Enter");
        await expect(card).toBeHidden();
        await expect(faces.last()).toContainText("浏览器验收人物");
        const state = await page.request.get(url + "/api/pvi/people").then(reply => reply.json());
        const group = state.groups.find(item => item.name === "浏览器验收人物");
        assert.equal(group.items.length, 2);

        await faces.last().focus();
        await page.keyboard.press("F2");
        await card.getByRole("button", {name: "移出人物组或关闭"}).click();
        await expect(card).toBeHidden();
        await expect(faces.last()).not.toContainText("浏览器验收人物");
        await faces.last().focus();
        await page.keyboard.press("F2");
        await card.getByRole("button", {name: "跳过或忽略此人像"}).click();
        await expect(card).toBeHidden();
        await expect(faces.last()).toContainText("已跳过");
        await page.getByRole("button", {name: "撤销", exact: true}).click();
        await expect(faces.last()).not.toContainText("已跳过");
        const afterUndo = await page.request.get(url + "/api/pvi/people").then(reply => reply.json());
        const candidate = afterUndo.groups.find(item => !item.saved);
        assert.ok(candidate);
        const candidateButton = page.locator('.people-tree [data-group="' + candidate.key + '"]');
        await page.getByRole("button", {name: "原图浏览", exact: true}).click();
        await candidateButton.click();
        await page.getByRole("button", {name: "人脸视图", exact: true}).click();
        const visible = faces.filter({visible: true});
        await expect(visible).toHaveCount(candidate.items.length);
        assert.deepEqual(await visible.evaluateAll(nodes => nodes.map(node => node.dataset.face)), candidate.items);
        await expect(page.locator(".people-right .people-originals a").first()).toBeVisible();
        await page.setViewportSize({width: 390, height: 700});
        await visible.first().press("F2");
        await expect(card).toBeVisible();
        assert.ok(await insideFrame());
        await input.press("Escape");
        await expect(card).toBeHidden();
        await page.setViewportSize({width: 1280, height: 800});
        await page.getByRole("button", {name: "聚类分布", exact: true}).click();
        const orbit = page.locator('.people-orbits button[data-face="' + candidate.items[0] + '"]');
        await expect(orbit).toBeVisible();
        const point = await orbit.boundingBox();
        await page.mouse.move(point.x + point.width / 2, point.y + point.height / 2);
        await expect(card).toBeVisible();
        assert.ok(await insideFrame());
        await expect(card.getByText("标记整组 · " + candidate.items.length + " 张人脸")).toBeVisible();
        await input.fill("分布标记样本");
        await input.press("Enter");
        await expect(page.locator(".people-tree")).toContainText("分布标记样本");
        await expect(card).toBeHidden();
        await expect(page.locator(".people-orbits")).toBeVisible();
        const finalState = await page.request.get(url + "/api/pvi/people").then(reply => reply.json());
        const marked = finalState.groups.find(item => item.name === "分布标记样本");
        assert.deepEqual(marked.items, candidate.items);
        const unnamed = finalState.faces.find(item => !finalState.groups.some(g => g.saved && g.items.includes(item.id))) ||
            finalState.faces.find(item => item.id === candidate.items[0]);
        await page.goto(url + "/post/" + unnamed.asset);
        const panel = page.getByRole("region", {name:"人物", exact:true});
        await expect(panel).toBeVisible();
        const inline = panel.getByRole("button", {name:/标记 未命名/}).first();
        await inline.click();
        await panel.getByRole("textbox").fill("详情标记样本");
        await panel.getByRole("button", {name:"保存", exact:true}).click();
        await panel.getByRole("link").first().click();
        await expect(page.locator(".people-center")).toBeVisible();
        await expect(page.locator(".people-tree [aria-pressed=true]")).toContainText(/详情标记样本|分布标记样本/);
        assert.deepEqual(errors, []);
        console.log("Face filtering, card containment, assignment, removal, skip, undo and marking from distribution passed.");
    } finally {
        await browser.close();
    }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
