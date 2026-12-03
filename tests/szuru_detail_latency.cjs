const assert = require("node:assert/strict");
const fs = require("node:fs");
const {chromium, expect} = require(require.resolve("@playwright/test", {paths:[require("node:path").resolve(__dirname,"../apps/web")]}));

(async () => {
    const {url, token, epoch} = JSON.parse(fs.readFileSync(process.argv[2]));
    const launch = await fetch(url + "/api/runtime/ui-ticket", {
        method:"POST", headers:{Authorization:"Bearer " + token, "Content-Type":"application/json"},
        body:JSON.stringify({epoch}),
    });
    const browser = await chromium.launch();
    try {
        const page = await browser.newPage();
        let neighbors = 0, firstTags = 0;
        let release;
        const gate = new Promise(resolve => {release = resolve;});
        await page.route("**/api/post/*/around*", async route => {
            neighbors++;
            if (neighbors === 1) await gate;
            else await new Promise(resolve => setTimeout(resolve, 650));
            await route.continue().catch(() => {});
        });
        page.on("request", req => {
            const target = new URL(req.url());
            if (target.pathname === "/api/pvi/tag-index" && target.searchParams.has("asset_id")) firstTags++;
        });
        await page.goto(url + "/session#ticket=" + (await launch.json()).ticket);
        await page.locator(".pvi-library-tile").first().click();
        await expect.poll(() => firstTags).toBeGreaterThan(0);
        const next = page.getByRole("button",{name:"下一张",exact:true});
        await expect(next).toBeEnabled();
        release();
        const timings=[], visited=[page.url()];
        for(let i=0;i<10;i++) {
            const before=page.url(), start=Date.now();
            await next.click();
            await expect.poll(() => page.url()).not.toBe(before);
            await expect(page.locator(".vistara-detail-film-items [aria-current] img")).toHaveAttribute("src",new RegExp(new URL(page.url()).pathname.match(/post\/([a-f0-9-]{36})/)[1]));
            timings.push(Date.now()-start);
            visited.push(page.url());
        }
        assert.equal(neighbors, 0);
        const previous = page.getByRole("button",{name:"上一张",exact:true});
        for (let i=9;i>=7;i--) {
            await previous.click();
            await expect(page).toHaveURL(visited[i]);
        }
        console.log(JSON.stringify({turns:10,neighborRequests:neighbors,turnMs:timings,tagsStartedBeforeFirstNeighbors:true}));
    } finally {await browser.close();}
})().catch(error=>{console.error(error.message);process.exitCode=1;});
