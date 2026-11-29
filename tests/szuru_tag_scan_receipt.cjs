const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium, expect} = require(require.resolve("@playwright/test", {paths: [path.resolve(__dirname, "../apps/web")]}));

async function check(browser, session, status) {
    const page = await browser.newPage();
    try {
        await page.request.post(session.url + "/ui-session", {
            headers: {Authorization: "Bearer " + session.token, Origin: session.url},
        });
        await page.addInitScript(() => sessionStorage.setItem("pvi-tag-albums", JSON.stringify({all:true, paths:[]})));
        const keys = [];
        await page.route("**/api/pvi/workstation", async route => {
            if (route.request().postDataJSON().action !== "scan_request") return route.continue();
            keys.push(route.request().headers()["idempotency-key"]);
            if (keys.length === 1) {
                if (status === 0) return route.abort();
                return route.fulfill({status, json: {description:"源选择已变化"}});
            }
            return route.fulfill({json: {requests:[{job_id:"test-receipt",state:"QUEUED"}]}});
        });
        await page.goto(session.url + "/?" + new URLSearchParams({state:JSON.stringify({tab:"tags"})}));
        const footer = page.locator(".tag-scan-footer");
        await footer.getByRole("button",{name:"扫描范围"}).click();
        await page.keyboard.press("Escape");
        await page.waitForFunction(() => document.querySelectorAll(".tag-scan-scope input:checked").length >= 3);
        const button = page.getByRole("button",{name:"扫描标签",exact:true});
        await button.click();
        await expect(button).toBeEnabled();
        await button.click();
        await expect.poll(() => keys.length).toBe(2);
        assert.ok(keys.every(key => /^[0-9a-f-]{36}$/.test(key)));
        if (status === 0) assert.equal(keys[0],keys[1]);
        else assert.notEqual(keys[0],keys[1]);
    } finally { await page.close(); }
}

(async()=>{
    const session=JSON.parse(fs.readFileSync(process.argv[2]));
    const browser=await chromium.launch();
    try {
        await check(browser,session,0);
        await check(browser,session,422);
        console.log("lost response reuses operation key and definitive rejection permits a fresh key");
    } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
