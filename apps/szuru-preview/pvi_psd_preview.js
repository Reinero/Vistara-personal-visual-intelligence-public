"use strict";

const {element, button} = require("./pvi_browse.js");
const router = require("./router.js");

let active;

function open(asset, opener) {
    if (active) {
        active.focus();
        return;
    }
    const session = crypto.randomUUID();
    const api = "/api/pvi/psd-preview/" + session + "/";
    const original = "/media/" + encodeURIComponent(asset) + "/detail";
    const abort = new AbortController();
    const dialog = element("dialog", "", {class: "pvi-psd-dialog", "aria-label": "PSD 交互式预览"});
    const tree = element("div", "", {class: "pvi-psd-tree", "aria-label": "图层树"});
    const canv = element("div", "", {class: "pvi-psd-canvas", tabindex: 0, "aria-label": "PSD 预览画布"});
    const progress = element("progress", "", {"aria-label": "正在读取 PSD 图层"});
    const note = element("span", "正在读取 PSD 图层…", {role: "status"});
    const pic = element("img", "", {alt: "PSD 合成图", draggable: "false", decoding: "async"});
    const name = element("span", "", {class: "pvi-psd-name"});
    const choices = new Map(), changes = new Map();
    let solo = null, closed = false, ready = false, rendered, timer, refresh;
    let sequence = 0, displayed = 0, rendering = false;
    let scale = 1, x = 0, y = 0, drag = null;

    function status(message, loading = false) {
        note.textContent = message;
        progress.hidden = !loading;
        if (loading) progress.setAttribute("aria-label", message);
    }

    function resetView() {
        scale = 1;
        x = y = 0;
        paint();
    }

    function paint() {
        const maxX = Math.max(0, (pic.clientWidth * scale - canv.clientWidth) / 2);
        const maxY = Math.max(0, (pic.clientHeight * scale - canv.clientHeight) / 2);
        x = Math.max(-maxX, Math.min(maxX, x));
        y = Math.max(-maxY, Math.min(maxY, y));
        pic.style.transform = "translate(" + x + "px," + y + "px) scale(" + scale + ")";
        canv.classList.toggle("can-pan", maxX > 0 || maxY > 0);
        zoom.textContent = Math.round(scale * 100) + "%";
    }

    function zoomBy(factor) {
        scale = Math.min(12, Math.max(1, scale * factor));
        paint();
    }
    const zoom = button("100%", resetView, "复位缩放和平移");
    const restore = button("恢复原始合成图", restoreOriginal);
    const close = button("关闭", () => dialog.close());
    const head = element("header");
    head.append(element("h2", "PSD 交互式预览"), name, close);
    const pane = element("aside");
    pane.append(element("h3", "图层"), tree);
    const tools = element("div", "", {class: "pvi-psd-tools"});
    tools.append(button("−", () => zoomBy(1 / 1.25), "缩小"), zoom,
        button("+", () => zoomBy(1.25), "放大"), restore);
    const view = element("section", "", {class: "pvi-psd-view"});
    const footer = element("div", "", {class: "pvi-psd-status"});
    footer.append(progress, note);
    view.append(canv, tools, footer);
    canv.append(pic);
    const body = element("div", "", {class: "pvi-psd-body"});
    body.append(pane, view);
    dialog.append(head, body);
    document.body.append(dialog);
    active = dialog;
    dialog.showModal();
    close.focus();

    async function request(action, payload, image = false) {
        const response = await fetch(api + action, {
            method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload),
            signal: abort.signal,
        });
        if (!response.ok) {
            const error = await response.json().catch(() => ({}));
            throw new Error(error.description || "PSD 图层预览暂不可用。");
        }
        return image ? response.blob() : response.json();
    }

    function showPicture(url, alt) {
        if (rendered && rendered !== url) URL.revokeObjectURL(rendered);
        rendered = url.startsWith("blob:") ? url : null;
        pic.alt = alt;
        if (pic.getAttribute("src") !== url) pic.src = url;
    }

    function restoreOriginal() {
        solo = null;
        changes.clear();
        sequence++;
        displayed = sequence;
        clearTimeout(timer);
        for (const {layer, box, soloButton} of choices.values()) {
            box.checked = layer.visible;
            soloButton.setAttribute("aria-pressed", "false");
        }
        showPicture(original, "PSD 原始合成图");
        resetView();
        if (ready) status("原始合成图");
    }

    function changed() {
        sequence++;
        status("正在生成图层预览…", true);
        clearTimeout(timer);
        timer = setTimeout(draw, 150);
    }

    async function draw() {
        if (rendering || closed || displayed === sequence) return;
        rendering = true;
        const revision = sequence, requestedSolo = solo;
        let url;
        try {
            const blob = await request("render", {visibility: Object.fromEntries(changes), solo}, true);
            if (closed || revision !== sequence) return;
            url = URL.createObjectURL(blob);
            const image = new Image();
            image.src = url;
            await image.decode();
            if (closed || revision !== sequence) return;
            showPicture(url, requestedSolo === null ? "调整可见性后的合成图" : "独立图层预览");
            url = null;
            status(requestedSolo === null ? "图层合成预览" : "独立预览 · " + choices.get(requestedSolo).label);
        } catch (error) {
            if (!closed && revision === sequence) status(error.message);
        } finally {
            if (url) URL.revokeObjectURL(url);
            rendering = false;
            displayed = Math.max(displayed, revision);
            if (!closed && displayed !== sequence) void draw();
        }
    }

    function fill(layers) {
        const parents = new Map([[null, tree]]);
        for (const layer of layers) {
            const block = element("div", "", {class: "pvi-psd-layer"});
            const row = element("div", "", {class: "pvi-psd-row"});
            const label = layer.name || (layer.group ? "未命名组" : "未命名图层");
            const box = element("input", "", {type: "checkbox", "aria-label": "显示图层 " + label});
            box.checked = layer.visible;
            const cap = element("label");
            cap.append(box, element("span", label, {title: label}));
            box.onchange = () => {
                if (box.checked === layer.visible) changes.delete(layer.id);
                else changes.set(layer.id, box.checked);
                if (solo !== null) choices.get(solo).soloButton.setAttribute("aria-pressed", "false");
                solo = null;
                if (!changes.size) restoreOriginal();
                else changed();
            };
            const soloButton = button("独览", () => {
                if (solo !== null) choices.get(solo).soloButton.setAttribute("aria-pressed", "false");
                if (solo === layer.id) {
                    solo = null;
                    if (!changes.size) restoreOriginal();
                    else changed();
                    return;
                }
                solo = layer.id;
                soloButton.setAttribute("aria-pressed", "true");
                resetView();
                changed();
            }, "独立预览 " + label);
            soloButton.setAttribute("aria-pressed", "false");
            choices.set(layer.id, {layer, box, soloButton, label});
            if (layer.group) {
                const children = element("div", "", {class: "pvi-psd-children", hidden: ""});
                const fold = button("▸", () => {
                    children.hidden = !children.hidden;
                    fold.textContent = children.hidden ? "▸" : "▾";
                    fold.setAttribute("aria-expanded", String(!children.hidden));
                }, "展开或折叠 " + label);
                fold.setAttribute("aria-expanded", "false");
                row.append(fold);
                parents.set(layer.id, children);
                block.append(row, children);
            } else {
                row.append(element("span", "", {class: "pvi-psd-spacer", "aria-hidden": "true"}));
                block.append(row);
            }
            row.append(cap, soloButton);
            parents.get(layer.parent).append(block);
        }
    }

    const observer = new ResizeObserver(paint);
    observer.observe(canv);
    pic.addEventListener("load", paint);
    canv.addEventListener("wheel", event => {
        event.preventDefault();
        zoomBy(Math.exp(-event.deltaY / 450));
    }, {passive: false});
    canv.addEventListener("pointerdown", event => {
        if (event.button !== 0 || !canv.classList.contains("can-pan")) return;
        drag = {id: event.pointerId, x: event.clientX - x, y: event.clientY - y};
        canv.setPointerCapture(event.pointerId);
    });
    canv.addEventListener("pointermove", event => {
        if (!drag || event.pointerId !== drag.id) return;
        x = event.clientX - drag.x;
        y = event.clientY - drag.y;
        paint();
    });
    canv.addEventListener("lostpointercapture", () => {drag = null;});

    function dispose() {
        if (closed) return;
        closed = true;
        clearTimeout(timer);
        clearInterval(refresh);
        observer.disconnect();
        abort.abort();
        window.removeEventListener("pagehide", dispose);
        if (rendered) URL.revokeObjectURL(rendered);
        pic.removeAttribute("src");
        void fetch(api + "close", {method: "POST", headers: {"Content-Type": "application/json"},
            body: "{}", keepalive: true}).catch(() => {});
        dialog.remove();
        if (active === dialog) active = null;
        if (opener && opener.isConnected) opener.focus({preventScroll: true});
    }
    dialog.addEventListener("contextmenu", event => event.preventDefault());
    dialog.addEventListener("close", dispose, {once: true});
    window.addEventListener("pagehide", dispose, {once: true});
    showPicture(original, "PSD 原始合成图");
    request("open", {asset_id: asset}).then(data => {
        if (closed) return;
        ready = true;
        name.textContent = data.name;
        fill(data.layers);
        status(data.layers.length ? "原始合成图" : "此 PSD 没有可切换的图层。");
        refresh = setInterval(() => {
            void request("touch", {}).catch(error => {
                if (closed) return;
                clearInterval(refresh);
                for (const control of tree.querySelectorAll("button,input")) control.disabled = true;
                status(error.message);
            });
        }, 30000);
    }).catch(error => {
        if (!closed) status(error.message);
    });
}

router.exit(null, (_, next) => {
    if (active && active.open) active.close();
    next();
});

module.exports = {open};
