const {chromium} = require(require.resolve("@playwright/test", {paths: [process.env.PVI_PLAYWRIGHT_ROOT]}));
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");
const [root] = process.argv.slice(2);
const session = JSON.parse(fs.readFileSync(path.join(root, "data/runtime/session.json"), "utf8"));
const reference = new Map(JSON.parse(fs.readFileSync(path.join(root, "assets.json"), "utf8")));

async function main() {
    const browser = await chromium.launch();
    try {
        const page = await browser.newPage({viewport: {width: 1200, height: 800}});
        const login = await page.request.post(session.url + "/ui-session", {
            headers: {Authorization: "Bearer " + session.token, Origin: session.url},
        });
        assert.equal(login.status(), 204);
        const began = performance.now();
        await page.goto(session.url + "/?" + new URLSearchParams({state: JSON.stringify({tab: "folders"})}),
            {waitUntil: "domcontentloaded"});
        const firstTile = page.locator(".pvi-library-tile img").first();
        await firstTile.evaluate(img => img.decode());
        const firstThumbnailMs = performance.now() - began;
        const rows = [];
        let version;
        while (rows.length < 128) {
            const state = JSON.stringify({tab: "folders", offset: rows.length});
            const query = new URLSearchParams({state, ...(version ? {home_view: version} : {})});
            const response = await page.request.get(session.url + "/api/pvi/library-items?" + query);
            assert.equal(response.status(), 200);
            const body = await response.json();
            assert.ok(body.items.length > 0);
            version ??= body.home_view.version;
            assert.equal(body.home_view.version, version);
            rows.push(...body.items);
        }
        assert.equal(new Set(rows.map(item => item.id)).size, rows.length);
        const samples = [];
        for (const item of rows.slice(0, 128)) {
            assert.ok(reference.has(item.id));
            const sample = await page.evaluate(async ({thumbnail, original}) => {
                const loaded = performance.now();
                const thumb = await fetch(thumbnail);
                if (!thumb.ok) throw new Error("Thumbnail HTTP " + thumb.status);
                const bitmap = await createImageBitmap(await thumb.blob());
                const dimensions = [bitmap.width, bitmap.height];
                bitmap.close();
                const thumbnailMs = performance.now() - loaded;
                const read = performance.now();
                const raw = await fetch(original);
                if (!raw.ok) throw new Error("Original HTTP " + raw.status);
                const bytes = await raw.arrayBuffer();
                const originalMs = performance.now() - read;
                const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
                return {thumbnailMs, originalMs, originalBytes: bytes.byteLength, dimensions,
                    sha256: Array.from(hash, value => value.toString(16).padStart(2, "0")).join("")};
            }, {thumbnail: item.thumbnailUrl, original: "/media/" + item.id + "/original"});
            assert.equal(sample.sha256, reference.get(item.id));
            samples.push(sample);
        }
        fs.writeFileSync(path.join(root, "media-formal.json"), JSON.stringify({firstThumbnailMs, samples}, null, 2));
    } finally {
        await browser.close();
    }
}
main().catch(error => {
    console.error(error.message.replaceAll(session.token, "[redacted]"));
    process.exitCode = 1;
});
