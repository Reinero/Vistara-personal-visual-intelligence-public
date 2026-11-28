const { chromium } = require(require.resolve("@playwright/test", {
    paths: [process.env.PVI_PLAYWRIGHT_ROOT || require("node:path").resolve(__dirname, "../apps/web")],
}));
const fs = require("node:fs");
const path = require("node:path");
const crypto = require("node:crypto");
const assert = require("node:assert/strict");

const [trial, input, observationMs = "45000"] = process.argv.slice(2);
const read = name => JSON.parse(fs.readFileSync(path.join(trial, name), "utf8"));
const { url, token } = read("data/runtime/session.json");
const fixture = read("fixture.json");
const saved = path.join(trial, "incremental.json");
const benchmark = path.join(trial, "benchmark.json");
const inventory = fs.existsSync(benchmark) ? read("benchmark.json") : {baseline_assets: 10001, new_assets: 120};
const terms = [{field: "raw_tag", value: "test_shape", group: "include"}];
const wd = {selection: "FIXED_SOURCES", source_ids: [fixture.members[0].source_id], support: "ANY"};
const home = state => "/api/pvi/library-items?" + new URLSearchParams({state: JSON.stringify(state)});
const cases = {
    home: home({tab: "folders"}),
    chinese: "/api/pvi/tag-index?" + new URLSearchParams({source: "any", q: "边界哨兵"}),
    combined: home({tab: "tags", source: "wd", terms: JSON.stringify([
        ...terms, {field: "raw_tag", value: "blue_sky", group: "exclude"},
    ])}),
    last: home({tab: "tags", offset: 966, terms: JSON.stringify(terms)}),
};
const headers = {Authorization: "Bearer " + token};
const busy = state => ["QUEUED", "RUNNING"].includes(state);

async function main() {
    const browser = await chromium.launch();
    try {
        const page = await browser.newPage();
        const request = page.request;
        const evidence = {idle: {}, busy: {}, ui: {}};
        const save = () => fs.writeFileSync(saved, JSON.stringify(evidence, null, 2));
        const measure = async (endpoint, data) => {
            const start = performance.now();
            const reply = data ? await request.post(url + endpoint, {data, headers, timeout: 60000})
                : await request.get(url + endpoint, {headers, timeout: 60000});
            const payload = await reply.json();
            return {
                ms: performance.now() - start, status: reply.status(),
                code: payload.error?.code ?? null, detail: payload.description ?? null,
                count: payload.total_count ?? payload.items?.length ?? null,
            };
        };
        await page.goto(url + "/#token=" + token);
        await page.locator(".pvi-library-tile").first().waitFor({timeout: 60000});
        for (const [name, endpoint] of Object.entries(cases)) {
            evidence.idle[name] = [];
            for (let index = 0; index < 3; index++)
                evidence.idle[name].push(await measure(endpoint));
        }
        save();
        const selection = {action: "add", root: input, display_name: "First incremental import"};
        const preview = await request.post(url + "/api/collections/lifecycle/preview", {data: selection, headers});
        assert.equal(preview.status(), 200, await preview.text());
        const start = performance.now();
        const confirmation = await request.post(url + "/api/collections/lifecycle/confirm", {
            data: {...selection, preview: (await preview.json()).preview},
            headers: {...headers, "Idempotency-Key": crypto.randomUUID()},
        });
        assert.equal(confirmation.status(), 200, await confirmation.text());
        const {job_id} = await confirmation.json();
        const elapsed = () => performance.now() - start;
        page.on("response", response => {
            if (!response.url().includes("/api/pvi/library-items")) return;
            (evidence.ui.responses ??= []).push({status: response.status(), ms: elapsed()});
        });
        const job = async () => {
            const response = await request.get(url + "/api/jobs/" + job_id, {headers});
            assert.equal(response.status(), 200, await response.text());
            return response.json();
        };
        const firstResponse = page.waitForResponse(r => r.url().includes("/api/pvi/library-items"), {timeout: 60000});
        const initialScreen = (async () => {
            await page.reload({waitUntil: "domcontentloaded"});
            const reply = await firstResponse;
            evidence.ui.initialStatus = reply.status();
            evidence.ui.initialResponseMs = elapsed();
            // Observe automatic recovery with no further user navigation through the end of the scan.
            try {
                await page.locator(".pvi-library-tile").first().waitFor({timeout: Number(observationMs)});
                evidence.ui.firstUsableMs = elapsed();
            } catch {
                evidence.ui.firstUsableMs = null;
            }
        })();
        const concurrentCases = {
            ...cases, coreCatalog: ["/api/browse/query", {limit: 42}],
            coreTagged: ["/api/browse/query", {
                filter_query: 'raw_tag:"test_shape" AND NOT raw_tag:"blue_sky"',
                query_schema_version: 3, prediction_scope: wd, limit: 42,
            }],
        };
        await Promise.all(Object.entries(concurrentCases).map(async ([name, endpoint]) => {
            evidence.busy[name] = [];
            for (let index = 0; index < 25; index++) {
                const {state} = await job();
                if (!busy(state)) break;
                const startedMs = elapsed();
                const sample = await measure(...[endpoint].flat());
                evidence.busy[name].push({state, startedMs, endedMs: elapsed(), ...sample});
                save();
            }
        }));
        let terminal = await job();
        while (busy(terminal.state)) {
            await new Promise(resolve => setTimeout(resolve, 100));
            terminal = await job();
        }
        evidence.job = {state: terminal.state, checkpoint: terminal.checkpoint, finishedByMs: elapsed()};
        save();
        await initialScreen;
        if (evidence.ui.firstUsableMs === null) {
            await page.reload();
            await page.locator(".pvi-library-tile").first().waitFor({timeout: 60000});
            evidence.ui.manualUsableMs = elapsed();
        }
        assert.equal(terminal.state, "SUCCEEDED");
        const recovered = await request.get(url + cases.home);
        const gallery = await recovered.json();
        assert.equal(recovered.status(), 200);
        const expected = inventory.baseline_assets + inventory.new_assets;
        assert.equal(gallery.total_count, expected);
        const ids = [];
        let cursor = null;
        do {
            const response = await request.post(url + "/api/browse/query", {
                headers, data: {limit: 200, ...(cursor ? {cursor} : {})},
            });
            assert.equal(response.status(), 200, await response.text());
            const reply = await response.json();
            await response.dispose();
            ids.push(...reply.items.map(item => item.asset_id));
            cursor = reply.next_cursor;
        } while (cursor);
        assert.equal(ids.length, expected);
        assert.equal(new Set(ids).size, expected);
        assert.deepEqual(gallery.items.map(item => item.id), ids.slice(0, 42));
        const filtered = await request.get(url + cases.combined);
        const last = await request.get(url + cases.last);
        const chinese = await request.get(url + cases.chinese);
        assert.equal(filtered.status(), 200);
        assert.equal(last.status(), 200);
        assert.equal(chinese.status(), 200);
        assert.equal((await filtered.json()).total_count, 1000);
        assert.equal((await last.json()).total_count, 1001);
        assert.equal((await chinese.json()).items.reduce((count, row) => count + row.count, 0), 1);
        evidence.recovered = {count: ids.length, unique: new Set(ids).size, ids};
        save();
    } finally {
        await browser.close();
    }
}

main().catch(error => {
    console.error(error.message.replaceAll(token, "[redacted]"));
    process.exitCode = 1;
});
