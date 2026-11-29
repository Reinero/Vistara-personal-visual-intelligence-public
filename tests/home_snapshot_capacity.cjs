const { chromium } = require(require.resolve("@playwright/test", {
    paths: [process.env.PVI_PLAYWRIGHT_ROOT || require("node:path").resolve(__dirname, "../apps/web")],
}));
const fs = require("node:fs");
const path = require("node:path");
const {randomUUID} = require("node:crypto");
const assert = require("node:assert/strict");

const [trial, input, minimumRunningMs = "0", retryId, operationId] = process.argv.slice(2);
const {url, token} = JSON.parse(fs.readFileSync(path.join(trial, "data/runtime/session.json"), "utf8"));
const auth = {Authorization: "Bearer " + token};
const firstPage = url + "/?" + new URLSearchParams({state: JSON.stringify({tab: "folders", source: "wd"})});
const saved = path.join(trial, "incremental.json");
const benchmark = path.join(trial, "benchmark.json");
const inventory = fs.existsSync(benchmark) ? JSON.parse(fs.readFileSync(benchmark)) :
    {baseline_assets: 10001, new_assets: 120};

async function main() {
    const browser = await chromium.launch();
    try {
        const page = await browser.newPage();
        const request = page.request;
        const unlocked = await request.post(url + "/ui-session", {headers: {...auth, Origin: url}});
        assert.equal(unlocked.status(), 204);
        let data = {job_id: retryId}, route = `/api/collections/lifecycle/${operationId}/retry`;
        if (!retryId) {
            const selection = {action: "add", root: input, display_name: "Home snapshot import"};
            const preview = await request.post(url + "/api/collections/lifecycle/preview", {headers: auth, data: selection});
            assert.equal(preview.status(), 200, await preview.text());
            route = "/api/collections/lifecycle/confirm";
            data = {...selection, preview: (await preview.json()).preview};
        }
        const started = performance.now();
        const confirm = await request.post(url + route, {
            headers: {...auth, "Idempotency-Key": randomUUID()},
            data,
        });
        assert.equal(confirm.status(), 200, await confirm.text());
        const {job_id} = await confirm.json();
        const elapsed = () => performance.now() - started;
        const job = async () => {
            const reply = await request.get(url + "/api/jobs/" + job_id, {headers: auth});
            assert.equal(reply.status(), 200);
            return reply.json();
        };
        const evidence = {workflow: [], pageVersions: [], expirations: []};
        if (retryId) evidence.retry_of = retryId;
        const save = () => fs.writeFileSync(saved, JSON.stringify(evidence, null, 2));
        let task = await job();
        while (["QUEUED", "RUNNING"].includes(task.state) && (task.checkpoint?.processed ?? 0) < 8) {
            await new Promise(resolve => setTimeout(resolve, 150));
            task = await job();
        }
        assert.equal(task.state, "RUNNING");
        const tiles = page.locator(".pvi-library-tile");
        const exactInput = page.getByPlaceholder("中文、别名或英文原词");
        const record = async (name, endpoint, action, accepts = () => true) => {
            const before = await job();
            const since = elapsed();
            const response = page.waitForResponse(r => r.url().includes(endpoint) && accepts(new URL(r.url())),
                {timeout: 25000});
            await action();
            const reply = await response;
            const body = await reply.json();
            const after = await job();
            evidence.workflow.push({
                name, status: reply.status(), startMs: since, ms: elapsed() - since,
                httpMs: reply.request().timing().responseEnd,
                before: before.state, after: after.state, processed: after.checkpoint?.processed,
                code: body.code ?? null,
            });
            save();
            assert.equal(reply.status(), 200, JSON.stringify(body));
            assert.equal(before.state, "RUNNING");
            assert.equal(after.state, "RUNNING");
            return body;
        };
        const sampleVersion = result => evidence.pageVersions.push(result.home_view?.version);
        const extended = Number(minimumRunningMs) >= 195_000;
        const rounds = extended ? [0, 0, Number(minimumRunningMs)] :
            Number(minimumRunningMs) ? [0, 0, 0, Number(minimumRunningMs)] : [0, 0, 0];
        const clientCount = extended ? Number(process.env.PVI_CAPACITY_HOME_CLIENTS || 2) : 1;
        assert.ok([1, 2, 4].includes(clientCount));
        const peers = [];
        for (let index = 1; index < clientCount; index++) {
            const peer = await browser.newPage();
            const login = await peer.request.post(url + "/ui-session", {headers: {...auth, Origin: url}});
            assert.equal(login.status(), 204);
            peers.push(peer);
        }
        if (clientCount === 4) {
            evidence.clients = clientCount;
            evidence.peerReads = [];
        }
        const checkView = (client, view) => client.get(url + "/api/pvi/home-view?" + new URLSearchParams({view}));
        let firstReadFinishedMs = 0;
        for (const [index, scheduled] of rounds.entries()) {
            const delayUntil = extended && index ? Math.max(scheduled, firstReadFinishedMs + 91_000) : scheduled;
            if (elapsed() < delayUntil) {
                await new Promise(resolve => setTimeout(resolve, delayUntil - elapsed()));
            }
            assert.equal((await job()).state, "RUNNING");
            if (extended && delayUntil) {
                const expired = await checkView(peers[0].request, evidence.pageVersions.at(-1));
                const code = (await expired.json()).code;
                evidence.expirations.push({elapsedMs: elapsed(), status: expired.status(), code});
                save();
                assert.equal(expired.status(), 409);
                assert.equal(code, "HOME_VIEW_STALE");
            }
            const first = await record("home", "/api/pvi/library-items", () => page.goto(firstPage));
            await tiles.first().waitFor();
            evidence.firstUsableMs ??= elapsed();
            assert.equal(first.home_view.updating, true);
            sampleVersion(first);
            firstReadFinishedMs = elapsed();
            const readPeers = async () => Promise.all(peers.map(async (peer, index) => {
                if (clientCount === 4 && index) {
                    await new Promise(resolve => setTimeout(resolve, index * 150));
                }
                const start = elapsed();
                const result = await peer.request.get(url + "/api/pvi/library-items?" +
                    new URLSearchParams({state: JSON.stringify({tab: "folders", offset: 42}),
                        home_view: first.home_view.version}));
                assert.equal(result.status(), 200);
                const recovered = await result.json();
                assert.equal(recovered.home_view.version, first.home_view.version);
                assert.equal(recovered.offset, 42);
                if (clientCount === 4) {
                    evidence.peerReads.push({
                        client: index + 2, startMs: start, ms: elapsed() - start, status: result.status(),
                    });
                    save();
                }
                await result.dispose();
            }));
            const concurrent = clientCount === 4 ? readPeers().catch(error => error) : null;
            const alias = await record("chinese", "/api/pvi/tag-index", () => exactInput.fill("边界哨兵"),
                link => link.searchParams.get("q") === "边界哨兵");
            assert.equal(alias.items.reduce((total, row) => total + row.count, 0), 1);
            sampleVersion(alias);
            const filtered = await record("combined", "/api/pvi/library-items", async () => {
                await exactInput.fill("test_shape $-tag:blue_sky");
                await page.locator(".pvi-lib-search").getByRole("button", {name: "搜索", exact: true}).click();
            });
            assert.equal(filtered.total_count, 1000);
            sampleVersion(filtered);
            const following = await record("page", "/api/pvi/library-items",
                () => page.locator(".pvi-library-tile").last().scrollIntoViewIfNeeded());
            assert.equal(following.offset, 42);
            assert.equal(following.total_count, 1000);
            sampleVersion(following);
            const slice = new Set(filtered.items.map(item => item.id));
            assert.ok(following.items.every(item => !slice.has(item.id)));
            if (concurrent) {
                const failure = await concurrent;
                if (failure instanceof Error) throw failure;
            } else {
                await readPeers();
            }
        }
        assert.ok(evidence.workflow.some(row => row.name === "page"));
        assert.equal(new Set(evidence.pageVersions).size, extended ? 3 : 1);
        const busyView = evidence.pageVersions.at(-1);
        const sameView = await request.get(url + "/api/pvi/home-view?" + new URLSearchParams({view: busyView}));
        assert.equal(sameView.status(), 200);
        while (["QUEUED", "RUNNING"].includes(task.state)) {
            await new Promise(resolve => setTimeout(resolve, 300));
            task = await job();
        }
        evidence.job = {state: task.state, checkpoint: task.checkpoint, finishedByMs: elapsed()};
        assert.ok(evidence.job.finishedByMs > Number(minimumRunningMs));
        save();
        assert.equal(task.state, "SUCCEEDED");
        const stale = await request.get(url + "/api/pvi/home-view?" + new URLSearchParams({view: busyView}));
        assert.equal(stale.status(), 409);
        assert.equal((await stale.json()).code, "HOME_VIEW_STALE");
        const endpoint = state => url + "/api/pvi/library-items?" + new URLSearchParams({state: JSON.stringify(state)});
        const home = await request.get(endpoint({tab: "folders"}));
        assert.equal(home.status(), 200);
        const gallery = await home.json();
        assert.equal(gallery.total_count, inventory.baseline_assets + inventory.new_assets);
        const ids = [];
        let cursor = null;
        do {
            const response = await request.post(url + "/api/browse/query", {
                headers: auth, data: {limit: 200, ...(cursor ? {cursor} : {})},
            });
            assert.equal(response.status(), 200, await response.text());
            const result = await response.json();
            await response.dispose();
            ids.push(...result.items.map(item => item.asset_id));
            cursor = result.next_cursor;
        } while (cursor);
        assert.equal(new Set(ids).size, ids.length);
        assert.deepEqual(gallery.items.map(item => item.id), ids.slice(0, 42));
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
