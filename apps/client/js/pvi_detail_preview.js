"use strict";

const router = require("./router.js");

let selectedPage;
function rememberPage(home, source, reply) {
    const ids = reply.items.map(item => item.id);
    if (!ids.length || !ids.every(id => typeof id === "string" && /^[0-9a-f-]{36}$/i.test(id))
            || new Set(ids).size !== ids.length) return;
    const scope = JSON.stringify([home, null, null, source, null, null, null, null]);
    selectedPage = {scope, time: performance.now(), data: {
        filmstrip: ids, filmstrip_start: reply.offset, total_count: reply.total_count,
    }};
}

let navigationWindow, priorWindow;
let pendingWindow;
let activeScope;
let navigationGeneration = 0;

function neighbors(scope, id, fetchAround) {
    if (activeScope !== scope) {
        activeScope = scope;
        navigationGeneration++;
        pendingWindow = navigationWindow = priorWindow = null;
    }
    const generation = navigationGeneration;
    if (selectedPage) {
        if (selectedPage.scope === scope) navigationWindow = selectedPage;
        selectedPage = null;
    }
    function request(anchor) {
        if (pendingWindow && pendingWindow.anchor === anchor) return pendingWindow.promise;
        const pending = {anchor};
        pendingWindow = pending;
        pending.promise = fetchAround(anchor).then(data => {
            if (generation === navigationGeneration && pendingWindow === pending) {
                priorWindow = navigationWindow;
                navigationWindow = {data, time: performance.now()};
            }
            return data;
        }).finally(() => {
            if (pendingWindow === pending) pendingWindow = null;
        });
        return pending.promise;
    }
    let window = navigationWindow;
    if ((!window || !window.data || !window.data.filmstrip || !window.data.filmstrip.includes(id))
            && priorWindow && priorWindow.data && priorWindow.data.filmstrip && priorWindow.data.filmstrip.includes(id)) {
        window = priorWindow;
    }
    const data = window && window.data;
    const strip = data && data.filmstrip;
    const at = strip ? strip.indexOf(id) : -1;
    if (at < 0 || performance.now() - window.time > 120000) return request(id);
    const position = data.filmstrip_start + at;
    const leftEdge = data.filmstrip_start > 0;
    const rightEdge = data.filmstrip_start + strip.length < data.total_count;
    if ((leftEdge && at === 0) || (rightEdge && at === strip.length - 1)) return request(id);
    if (window === navigationWindow && leftEdge && at <= 2) request(strip[0]).catch(() => {});
    else if (window === navigationWindow && rightEdge && at >= strip.length - 4) request(strip[strip.length - 1]).catch(() => {});
    else if (performance.now() - window.time > 5000 && !pendingWindow) request(id).catch(() => {});
    const start = Math.max(0, Math.min(at - 3, strip.length - 8));
    return Promise.resolve(Object.assign({}, data, {position,
        filmstrip: strip.slice(start, start + 8), filmstrip_start: data.filmstrip_start + start,
        prev: at ? {id: strip[at - 1]} : null,
        next: at + 1 < strip.length ? {id: strip[at + 1]} : null,
    }));
}

const prepared = new Map();
let activeEntry;
let activeIndicator;
const maxEncodedBytes = 12 * 1024 * 1024;

function clear(except = []) {
    for (const [key, entry] of prepared) {
        if (!except.includes(key)) {
            prepared.delete(key);
            entry.abort.abort();
            entry.promise.then(release, () => {});
        }
    }
}

function release(image) {
    if (!image.dataset.borrowedPreview && image.src.startsWith("blob:")) URL.revokeObjectURL(image.src);
}

function prepare(id, original = false, psd = false, requireComposite = false) {
    const abort = new AbortController();
    const entry = {abort};
    entry.promise = (async () => {
        const variant = original ? "original" : "detail";
        const regular = "/media/" + encodeURIComponent(id) + "/" + variant;
        const url = psd ? psdCompositeUrl(id) : regular;
        let response = await fetch(url, {signal: abort.signal});
        for (const delay of requireComposite ? [120, 240, 480, 960] : [120, 240]) {
            if (response.status !== 429 && !(requireComposite && response.status === 503)) break;
            await new Promise(resolve => setTimeout(resolve, delay));
            response = await fetch(url, {signal: abort.signal});
        }
        const composite = psd && response.ok;
        if (!response.ok && psd && !requireComposite) response = await fetch(regular, {signal: abort.signal});
        if (!response.ok) throw new Error("图片请求失败（HTTP " + response.status + "）");
        const blob = await response.blob();
        const largePreview = psd || blob.type === "image/gif";
        if (!original && blob.size > (largePreview ? 32 * 1024 * 1024 : maxEncodedBytes)) {
            throw new Error("详情预览超出大小限制");
        }
        const image = new Image();
        image.src = URL.createObjectURL(blob);
        try {
            await image.decode();
            if (abort.signal.aborted) throw new Error("预览加载已取消");
            image.dataset.pviReadyAt = performance.now();
            if (composite) image.dataset.psdCompositeAsset = id;
            if (original) image.dataset.pviOriginal = "true";
            return image;
        } catch (error) {
            release(image);
            throw error;
        }
    })();
    return entry;
}

function largeGif(post) {
    return post.mimeType === "image/gif" && post.fileSize > 32 * 1024 * 1024
        && post.canvasWidth * post.canvasHeight * 4 <= 32 * 1024 * 1024;
}

function animation(id) {
    const abort = new AbortController();
    const image = new Image();
    const promise = new Promise((resolve, reject) => {
        let frame;
        function ready() {
            cancelAnimationFrame(frame);
            image.onload = null;
            image.dataset.pviReadyAt = performance.now();
            resolve(image);
        }
        function checkSize() {
            // A GIF can paint progressively as soon as the decoder knows its canvas.
            // decode() on an offscreen animated image waits for the full resource.
            if (image.naturalWidth) ready();
            else frame = requestAnimationFrame(checkSize);
        }
        image.onload = ready;
        image.onerror = () => {
            if (abort.signal.aborted) return;
            if (!image.title) {
                image.title = "动画暂不可用，当前显示静态预览。";
                image.src = "/media/" + encodeURIComponent(id) + "/detail";
            } else {
                cancelAnimationFrame(frame);
                reject(new Error("动画和静态预览均无法加载。"));
            }
        };
        abort.signal.addEventListener("abort", () => {
            cancelAnimationFrame(frame);
            image.removeAttribute("src");
            reject(new Error("预览加载已取消"));
        }, {once:true});
        image.src = "/media/" + encodeURIComponent(id) + "/animation";
        checkSize();
    });
    return {abort, promise};
}

function take(scope, id, original, psd = false, gif = false) {
    const key = scope + ":" + id;
    const entry = !original && !psd && !gif && prepared.get(key);
    if (entry) prepared.delete(key);
    if ((psd || gif) && prepared.has(key)) {
        const regular = prepared.get(key);
        prepared.delete(key);
        regular.abort.abort();
        regular.promise.then(release, () => {});
    }
    const task = gif ? animation(id) : entry || prepare(id, original, psd);
    activeEntry = task;
    return task.promise;
}

function warm(scope, ids) {
    const keys = ids.filter(Boolean).map(id => [scope + ":" + id, id]);
    clear(keys.map(([key]) => key));
    for (const [key, id] of keys) {
        if (prepared.has(key)) continue;
        const entry = prepare(id);
        prepared.set(key, entry);
        entry.promise.catch(() => {
            if (prepared.get(key) === entry) prepared.delete(key);
        });
    }
}

router.exit(null, (_, next) => {
    if (activeIndicator) activeIndicator.done();
    if (activeEntry) {
        activeEntry.abort.abort();
        activeEntry = null;
    }
    next();
});
router.enter(null, (ctx, next) => {
    if (!ctx.path.startsWith("/post/")) {
        navigationGeneration++;
        pendingWindow = navigationWindow = priorWindow = null;
        clear();
    }
    next();
});

function opening(label) {
    const status = document.createElement("div");
    status.className = "pvi-detail-loading";
    status.setAttribute("role", "status");
    const text = document.createElement("span");
    const bar = document.createElement("progress");
    status.append(text, bar);
    const update = value => {
        text.textContent = value;
        bar.setAttribute("aria-label", value);
    };
    update(label);
    const timer = setTimeout(() => document.body.append(status), 160);
    const indicator = {update, done: () => {
        clearTimeout(timer);
        status.remove();
        if (activeIndicator === indicator) activeIndicator = null;
    }};
    activeIndicator = indicator;
    return indicator;
}
function psdCompositeUrl(id) {
    return "/media/" + encodeURIComponent(id) + "/psd-composite";
}

function originalSupported(post) {
    const budget = 32 * 1024 * 1024;
    const browserFormats = ["image/jpeg", "image/png", "image/webp", "image/bmp", "image/gif", "image/x-icon", "image/avif"];
    return browserFormats.includes(post.mimeType) && post.canvasWidth * post.canvasHeight * 4 <= budget && post.fileSize <= budget;
}

module.exports = {rememberPage, neighbors, take, warm, clear, release, prepare, opening, originalSupported, psdCompositeUrl, largeGif, animation};
