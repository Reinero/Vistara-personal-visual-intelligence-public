"use strict";

const router = require("./router.js");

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
    if (image.src.startsWith("blob:")) URL.revokeObjectURL(image.src);
}

function prepare(id, original = false, psd = false) {
    const abort = new AbortController();
    const entry = {abort};
    entry.promise = (async () => {
        const variant = original ? "original" : "detail";
        const regular = "/media/" + encodeURIComponent(id) + "/" + variant;
        const url = psd ? psdCompositeUrl(id) : regular;
        let response = await fetch(url, {signal: abort.signal});
        for (const delay of [120, 240]) {
            if (response.status !== 429) break;
            await new Promise(resolve => setTimeout(resolve, delay));
            response = await fetch(url, {signal: abort.signal});
        }
        if (!response.ok && psd) response = await fetch(regular, {signal: abort.signal});
        if (!response.ok) throw new Error("目标图片暂不可读");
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
            if (original) image.dataset.pviOriginal = "true";
            return image;
        } catch (error) {
            release(image);
            throw error;
        }
    })();
    return entry;
}

function take(scope, id, original, psd = false) {
    const key = scope + ":" + id;
    const entry = !original && !psd && prepared.get(key);
    if (entry) prepared.delete(key);
    if (psd && prepared.has(key)) {
        const regular = prepared.get(key);
        prepared.delete(key);
        regular.abort.abort();
        regular.promise.then(release, () => {});
    }
    const task = entry || prepare(id, original, psd);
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
    if (!ctx.path.startsWith("/post/")) clear();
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

module.exports = {take, warm, clear, release, prepare, opening, originalSupported, psdCompositeUrl};
