"use strict";

const {element, button} = require("./pvi_browse.js");

function viewport() {
    const canvas = element("div", "", {class:"pvi-psd-canvas", tabindex:0, "aria-label":"PSD 预览画布"});
    const picture = element("img", "", {alt:"", draggable:"false", decoding:"async"});
    const tools = element("div", "", {class:"pvi-psd-tools"});
    let scale = 1, x = 0, y = 0, drag;
    const zoom = button("适屏", reset, "复位缩放和平移");
    tools.append(button("−", () => zoomBy(1 / 1.25), "缩小"), zoom, button("+", () => zoomBy(1.25), "放大"));
    canvas.append(picture);
    function reset() {
        scale = 1;
        x = y = 0;
        paint();
    }
    function paint() {
        const maxX = Math.max(0, (picture.clientWidth * scale - canvas.clientWidth) / 2);
        const maxY = Math.max(0, (picture.clientHeight * scale - canvas.clientHeight) / 2);
        x = Math.max(-maxX, Math.min(maxX, x));
        y = Math.max(-maxY, Math.min(maxY, y));
        picture.style.transform = "translate(" + x + "px," + y + "px) scale(" + scale + ")";
        canvas.classList.toggle("can-pan", maxX > 0 || maxY > 0);
        zoom.textContent = scale === 1 ? "适屏" : Math.round(scale * 100) + "%";
    }
    function zoomBy(factor) {
        scale = Math.min(12, Math.max(1, scale * factor));
        paint();
    }
    const observer = new ResizeObserver(paint);
    observer.observe(canvas);
    picture.addEventListener("load", paint);
    canvas.addEventListener("wheel", event => {
        event.preventDefault();
        zoomBy(Math.exp(-event.deltaY / 450));
    }, {passive:false});
    canvas.addEventListener("pointerdown", event => {
        if (event.button !== 0 || !canvas.classList.contains("can-pan")) return;
        drag = {id:event.pointerId, x:event.clientX - x, y:event.clientY - y};
        canvas.setPointerCapture(event.pointerId);
    });
    canvas.addEventListener("pointermove", event => {
        if (!drag || event.pointerId !== drag.id) return;
        x = event.clientX - drag.x;
        y = event.clientY - drag.y;
        paint();
    });
    canvas.addEventListener("lostpointercapture", () => { drag = null; });
    return {
        canvas, tools, reset,
        show(url, alt) {
            picture.alt = alt;
            if (picture.getAttribute("src") !== url) picture.src = url;
        },
        close() {
            observer.disconnect();
            picture.removeAttribute("src");
        },
    };
}

/* A single in-flight render shares the worker with original decoding. Bounded
   session-local URLs give repeated states immediate display. */
function pictures(request, view, status) {
    const cache = new Map();
    const budget = 32 * 1024 * 1024;
    let size = 0, desired, busy = false, ended = false, displayed;
    function prune() {
        for (const [key, entry] of cache) {
            if (size <= budget && cache.size <= 7) break;
            if (key === displayed || entry === cache.get(desired.key)) continue;
            URL.revokeObjectURL(entry.url);
            size -= entry.size;
            cache.delete(key);
        }
    }
    function show(entry) {
        displayed = desired.key;
        view.show(entry.url, desired.label);
        status(desired.label);
        prune();
    }
    async function pump() {
        const candidate = desired;
        if (ended || busy || !candidate || cache.has(candidate.key)) return;
        busy = true;
        status(candidate.action === "original" ? "正在读取高清原始合成图…" : "正在生成图层预览…", true);
        let url;
        try {
            const blob = await request(candidate.action, candidate.body, true);
            if (ended) return;
            url = URL.createObjectURL(blob);
            const pic = new Image();
            pic.src = url;
            await pic.decode();
            if (ended) return;
            cache.set(candidate.key, {url, size:blob.size});
            size += blob.size;
            url = null;
            if (desired.key === candidate.key) show(cache.get(candidate.key));
            else prune();
        } catch (error) {
            if (!ended && desired.key === candidate.key) status(error.message);
        } finally {
            if (url) URL.revokeObjectURL(url);
            busy = false;
            if (!ended && desired.key !== candidate.key) void pump();
        }
    }
    return {
        load(next) {
            if (desired && desired.key === next.key && desired.label === next.label) return;
            desired = next;
            const known = cache.get(next.key);
            if (known) {
                cache.delete(next.key);
                cache.set(next.key, known);
                show(known);
            } else {
                status(next.action === "original" ? "正在读取高清原始合成图…" : "正在生成图层预览…", true);
                void pump();
            }
        },
        close() {
            ended = true;
            for (const {url} of cache.values()) URL.revokeObjectURL(url);
            cache.clear();
        },
    };
}
module.exports = {viewport, pictures};
