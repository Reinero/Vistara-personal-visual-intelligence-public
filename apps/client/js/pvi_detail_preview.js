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
                const span = data.span;
                const ordered = span && Array.isArray(span.ids) && span.ids.length <= 96 &&
                    span.ids[data.position - span.start] === anchor ?
                    Object.assign({}, data, {filmstrip: span.ids, filmstrip_start: span.start}) : data;
                navigationWindow = {data: ordered, time: performance.now()};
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
    const margin = strip.length >= 32 ? 16 : 3;
    if (!pendingWindow && window === navigationWindow && leftEdge && at < margin) request(strip[0]).catch(() => {});
    else if (!pendingWindow && window === navigationWindow && rightEdge && at >= strip.length - margin)
        request(strip[strip.length - 1]).catch(() => {});
    else if (performance.now() - window.time > 5000 && !pendingWindow && !data.span)
        request(id).catch(() => {});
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

function waitForRetry(signal, ms) {
    return new Promise((resolve, reject) => {
        const cancel = () => {
            clearTimeout(timer);
            reject(new DOMException("预览已取消", "AbortError"));
        };
        const timer = setTimeout(() => {
            signal.removeEventListener("abort", cancel);
            resolve();
        }, ms);
        if (signal.aborted) cancel();
        else signal.addEventListener("abort", cancel, {once: true});
    });
}

async function mediaError(response) {
    const {code} = await response.json().catch(() => ({}));
    let message;
    if (response.status === 429) message = "图片处理繁忙，请稍后重试。";
    else if (response.status === 504 || code === "RASTER_DECODE_TIMEOUT") message = "清晰预览加载超时，请稍后重试。";
    else if (response.status === 404 || code === "ASSET_FILE_MISSING") message = "原图已移走或不可用，请检查文件位置。";
    else if (code === "ASSET_CONTENT_CHANGED") message = "原图已变化，请重新入库。";
    else if (code === "MEDIA_DESCRIPTION_INVALID" || code === "IMAGE_DECODE_FAILED") message = "无法解码图片，请检查原文件。";
    else message = "图片请求失败（HTTP " + response.status + "）。";
    return new Error(message);
}

function prepare(id, original = false, psd = false, requireComposite = false, background = false) {
    const abort = new AbortController();
    const entry = {abort, background};
    entry.promise = (async () => {
        const variant = original ? "original" : "detail";
        const regular = "/media/" + encodeURIComponent(id) + "/" + variant;
        const signal = abort.signal;
        // Only an already verified fit can precede the full PSD composite.
        // A miss must not launch a second decode or relabel the thumbnail.
        let response;
        if (psd && !requireComposite) {
            const fit = await fetch(regular + "?priority=foreground&cached_only=true", {signal});
            if (fit.status === 200) response = fit;
            else if (fit.status !== 204 && fit.status !== 429) throw await mediaError(fit);
        }
        const cachedPsd = !!response;
        let attempt = 0;
        const deadline = performance.now() + 96000;
        let preparing = false;
        const delays = requireComposite ? [120, 240, 480, 960] : [60, 120, 240, 480, 800, 1000];
        while (!cachedPsd) {
            const priority = entry.background ? (preparing ? "adjacent" : "prefetch") : "foreground";
            const url = psd ? psdCompositeUrl(id) : original ? regular : regular + "?priority=" + priority;
            response = await fetch(url, {signal});
            if (response.status === 204) {
                if (!entry.background && priority !== "foreground") continue;
                throw new Error("此格式仅在选中时解码。");
            }
            if (response.status === 202) {
                if (performance.now() >= deadline) throw new Error("大图预览生成超时，请稍后重试。");
                if (!entry.background && activeEntry === entry && activeIndicator) {
                    activeIndicator.update("正在准备大图预览，可继续切换图片…");
                }
                await waitForRetry(signal, entry.background && !preparing ? 400 : 100);
                preparing = true;
                continue;
            }
            if (response.status !== 429 && !(requireComposite && response.status === 503)) break;
            if (attempt >= (entry.background ? 1 : delays.length)) break;
            if (response.body) await response.body.cancel();
            await waitForRetry(signal, delays[attempt++]);
        }
        const composite = psd && !cachedPsd && response.ok;
        if (!response.ok && psd && !requireComposite) response = await fetch(regular, {signal});
        if (!response.ok) throw await mediaError(response);
        entry.binding = response.headers.get("X-PVI-Preview-Binding");
        const format = response.headers.get("X-PVI-Image-Format");
        if (entry.background && (format === "GIF" || format === "WEBP" || format === "PSD")) {
            if (response.body) await response.body.cancel();
            throw new Error("此格式仅在选中时解码。");
        }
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
            entry.reusable = !original && !psd && !!entry.binding && format !== "GIF" && format !== "WEBP"
                && image.naturalWidth <= 1600 && image.naturalHeight <= 1600;
            if (entry.reusable) entry.ready = image;
            image.dataset.pviReadyAt = performance.now();
            if (composite) image.dataset.psdCompositeAsset = id;
            if (cachedPsd) image.dataset.pviPsdFit = id;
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

// Three off-screen fit1600 RGBA surfaces at most (29.3 MiB). Charge
// the full 1600-square cost before dispatch, even for smaller images.
const decodedBudget = 32 * 1024 * 1024;
const previewLimit = Math.floor(decodedBudget / (1600 * 1600 * 4));
let generation = 0;
let selectedKey;
let lastId;
let direction = 1;
let leaving;

function discardLeaving() {
    if (leaving) release(leaving.task.ready);
    leaving = null;
}

function reserve(key, task) {
    if (prepared.has(key)) return;
    while (prepared.size >= previewLimit) {
        const oldest = prepared.keys().next().value;
        const dropped = prepared.get(oldest);
        prepared.delete(oldest);
        dropped.abort.abort();
        dropped.promise.then(release, () => {});
    }
    prepared.set(key, task);
    task.promise.catch(() => {
        if (prepared.get(key) === task) prepared.delete(key);
    });
}

async function take(scope, id, original, psd = false, gif = false, binding, onReady) {
    const key = scope + ":" + id;
    let task = prepared.get(key);
    prepared.delete(key);
    // Claim the target before inserting the departing frame. Otherwise a
    // full three-entry map evicts its oldest entry, often the very next hit.
    if (leaving) {
        if (leaving.key !== key && !prepared.has(leaving.key)) {
            reserve(leaving.key, leaving.task);
            leaving = null;
        } else discardLeaving();
    }
    if (task && (original || psd || gif || (task.ready &&
            (task.binding !== binding || performance.now() - Number(task.ready.dataset.pviReadyAt) > 6000)))) {
        task.abort.abort();
        task.promise.then(release, () => {});
        task = null;
    }
    if (!task) task = gif ? animation(id) : prepare(id, original, psd);
    task.background = false;
    activeEntry = task;
    const image = task.ready || await task.promise;
    if (activeEntry !== task || task.abort.signal.aborted) {
        release(image);
        throw new DOMException("预览已取消", "AbortError");
    }
    if (!original && !psd && !gif && binding && task.binding !== binding) {
        release(image);
        throw new Error("文件绑定已更新，请重新打开图片。");
    }
    if (!original && !psd && !gif && task.reusable && binding) {
        task.key = key;
        task.image = image;
        if (task.ready && onReady) onReady(image);
    }
    return image;
}

// Preserve the bytes and decoded resource, never an old page or its listeners.
function rememberDisplayed(task) {
    if (!task.image || !task.image.isConnected || !task.image.src.startsWith("blob:")) return;
    const copy = task.image.cloneNode(false);
    copy.removeAttribute("style");
    copy.removeAttribute("class");
    delete copy.dataset.pviNavigationTimings;
    task.image.dataset.borrowedPreview = "true";
    leaving = {key:task.key, task:{abort:new AbortController(), binding:task.binding,
        reusable:true, ready:copy, promise:Promise.resolve(copy)}};
}

function selecting(scope, id) {
    generation++;
    const key = scope + ":" + id;
    if (selectedKey && selectedKey.startsWith(scope + ":")) {
        lastId = selectedKey.slice(scope.length + 1);
    } else {
        lastId = null;
        direction = 1;
        discardLeaving();
        clear();
    }
    selectedKey = key;
    // A second look-ahead can still be decoding when the first image
    // becomes current. Keep it only within this exact scope and direction.
    const order = navigationWindow && navigationWindow.data.filmstrip || [];
    const at = order.indexOf(id);
    const keep = at >= 0 && order[at - direction] === lastId ? order[at + direction] : null;
    for (const [k, entry] of prepared) {
        if (k !== key && !entry.reusable && (!keep || k !== scope + ":" + keep)) {
            prepared.delete(k);
            entry.abort.abort();
            entry.promise.then(release, () => {});
        }
    }
}

async function warm(scope, around) {
    const current = generation;
    const strip = around.filmstrip || [];
    const position = around.position - around.filmstrip_start;
    if (around.next && around.next.id === lastId) direction = -1;
    if (around.prev && around.prev.id === lastId) direction = 1;
    const ids = [strip[position + direction], strip[position - direction], strip[position + 2 * direction]]
        .filter(Boolean);
    const keys = ids.map(id => scope + ":" + id);
    clear(keys);
    // A random jump is a poor predictor of its neighbors. Let another
    // selection cancel speculative reads before they reach the disk.
    if (lastId && ![around.next, around.prev].some(item => item && item.id === lastId)) {
        await new Promise(resolve => setTimeout(resolve, 180));
    }
    for (const id of ids) {
        if (current !== generation) return;
        const key = scope + ":" + id;
        const pending = prepared.get(key);
        if (pending) {
            if (!pending.ready) await pending.promise.catch(() => {});
            continue;
        }
        const entry = prepare(id, false, false, false, true);
        reserve(key, entry);
        try { await entry.promise; } catch (_) { /* foreground retries independently */ }
    }
}

router.exit(null, (_, next) => {
    if (activeIndicator) activeIndicator.done();
    generation++;
    discardLeaving();
    if (activeEntry) {
        rememberDisplayed(activeEntry);
        activeEntry.abort.abort();
        activeEntry = null;
    }
    next();
});
router.enter(null, (ctx, next) => {
    if (!ctx.path.startsWith("/post/")) {
        navigationGeneration++;
        selectedKey = null;
        discardLeaving();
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

module.exports = {rememberPage, neighbors, take, selecting, warm, clear, release, prepare, opening, originalSupported, psdCompositeUrl, largeGif, animation};
