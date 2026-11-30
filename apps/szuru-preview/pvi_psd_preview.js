"use strict";

const {element, button} = require("./pvi_browse.js");
const {inspector} = require("./pvi_psd_inspector.js");
const {viewport, pictures, fullScreen} = require("./pvi_psd_render.js");
const {psdCompositeUrl} = require("./pvi_detail_preview.js");
const router = require("./router.js");

let active;

function open(asset, opener) {
    if (active) {
        active.focus();
        return;
    }
    const api = "/api/pvi/psd-preview/" + crypto.randomUUID() + "/";
    const original = "/media/" + encodeURIComponent(asset) + "/detail";
    const abort = new AbortController();
    const dialog = element("dialog", "", {class:"pvi-psd-dialog", "aria-label":"PSD 交互式预览"});
    const view = viewport();
    const progress = element("progress", "", {"aria-label":"正在读取 PSD 图层"});
    const note = element("span", "正在读取 PSD 图层…", {role:"status"});
    const name = element("strong", "PSD 交互式预览");
    const dimensions = element("span");
    const heading = element("div", "", {class:"pvi-psd-name"});
    heading.append(name, dimensions);
    const head = element("header");
    const screen = fullScreen(dialog);
    const close = button("关闭", () => dialog.close());
    head.append(heading, screen.toggle, close);
    const footer = element("div", "", {class:"pvi-psd-status"});
    footer.append(progress, note);
    const panel = element("section", "", {class:"pvi-psd-view"});
    panel.append(view.canvas, view.tools, footer);
    const modes = element("nav", "", {class:"pvi-psd-modes", "aria-label":"预览方式"});
    const body = element("div", "", {class:"pvi-psd-body"});
    body.append(panel);
    dialog.append(head, modes, body);
    const state = {mode:"original", selected:null, solo:null, visibility:new Map(), opacity:new Map()};
    const layers = new Map(), modeButtons = new Map();
    let controls, refresh, closed = false, viewportLayers, viewportOriginal;
    const frames = pictures(request, view, status);

    for (const [kind, label] of [["original","原始合成"], ["composite","图层合成"], ["solo","独立图层"]]) {
        const tab = button(label, () => switchMode(kind));
        tab.disabled = true;
        tab.setAttribute("aria-pressed", String(kind === state.mode));
        modeButtons.set(kind, tab);
        modes.append(tab);
    }

    function status(message, loading = false) {
        note.textContent = message;
        progress.hidden = !loading;
        if (loading) progress.setAttribute("aria-label", message);
    }
    async function request(action, payload, image = false) {
        let response;
        if (action === "original") {
            response = await fetch(psdCompositeUrl(asset), {signal:abort.signal});
            if (!response.ok) response = await fetch(original, {signal:abort.signal});
        } else {
            response = await fetch(api + action, {
                method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(payload), signal:abort.signal,
            });
        }
        if (!response.ok) {
            const error = await response.json().catch(() => ({}));
            throw new Error(error.description || "PSD 图层预览暂不可用。");
        }
        return image ? response.blob() : response.json();
    }
    function switchMode(mode) {
        if (mode === "solo" && state.selected === null) return;
        state.mode = mode;
        if (mode === "solo") state.solo = state.selected;
        for (const [key, tab] of modeButtons) tab.setAttribute("aria-pressed", String(key === mode));
        controls.update(state);
        draw();
    }
    function draw(delay = 0) {
        if (!controls) return;
        const mode = state.mode;
        if (mode === "original" || (mode === "composite" && !state.visibility.size && !state.opacity.size)) {
            const label = mode === "original" ? "原始合成图" : "图层合成";
            const region = viewportOriginal && view.zoomed() && view.region();
            if (region) frames.load({key:"original:" + JSON.stringify(region), action:"original-region",
                body:region, region, label}, delay);
            else frames.load({key:"original", action:"original", body:{}, label}, delay);
        } else {
            const body = mode === "solo" ? {solo:state.solo} : {
                visibility:Object.fromEntries(state.visibility), opacity:Object.fromEntries(state.opacity),
            };
            const label = mode === "solo" ? "独立预览 · " + controls.label(state.solo) : "图层合成";
            const region = mode === "composite" && viewportLayers && view.region();
            if (region) body.viewport = region;
            frames.load({key:JSON.stringify(body), action:"render", body, label, region}, delay);
        }
    }
    function dispose() {
        if (closed) return;
        closed = true;
        clearInterval(refresh);
        screen.close();
        view.close();
        frames.close();
        abort.abort();
        window.removeEventListener("pagehide", dispose);
        void fetch(api + "close", {method:"POST", headers:{"Content-Type":"application/json"},
            body:"{}", keepalive:true}).catch(() => {});
        dialog.remove();
        if (active === dialog) active = null;
        if (opener && opener.isConnected) opener.focus({preventScroll:true});
    }
    dialog.addEventListener("contextmenu", event => event.preventDefault());
    dialog.addEventListener("close", dispose, {once:true});
    window.addEventListener("pagehide", dispose, {once:true});
    document.body.append(dialog);
    active = dialog;
    dialog.showModal();
    close.focus();
    view.show("/media/" + encodeURIComponent(asset) + "/thumbnail", "PSD 缩略图");
    request("open", {asset_id:asset}).then(data => {
        if (closed) return;
        name.textContent = data.name;
        dimensions.textContent = data.width + " × " + data.height + " · " + data.color_mode + "/" + data.depth;
        for (const layer of data.layers) layers.set(layer.id, layer);
        const initial = data.layers.find(layer => !layer.group);
        state.selected = initial ? initial.id : null;
        controls = inspector(data.layers, {
            select(id) { state.selected = id; controls.update(state); },
            toggle(id) {
                const layer = layers.get(id);
                if (state.visibility.has(id)) state.visibility.delete(id);
                else state.visibility.set(id, !layer.visible);
                switchMode("composite");
            },
            opacity(value) {
                if (value === layers.get(state.selected).opacity) state.opacity.delete(state.selected);
                else state.opacity.set(state.selected, value);
                switchMode("composite");
            },
            solo() { switchMode("solo"); },
            restore() {
                state.visibility.clear();
                state.opacity.clear();
                switchMode("composite");
            },
        });
        body.append(controls.pane);
        viewportLayers = data.viewport_layers;
        viewportOriginal = data.viewport_original;
        view.configure(data.width, data.height, () => {
            if ((state.mode === "composite" && viewportLayers) || (state.mode === "original" && viewportOriginal))
                draw(100);
        });
        for (const [key, tab] of modeButtons) tab.disabled = key === "solo" && state.selected === null;
        switchMode("original");
        refresh = setInterval(() => {
            void request("touch", {}).catch(error => {
                if (closed) return;
                clearInterval(refresh);
                for (const control of [...controls.pane.querySelectorAll("button,input"), ...modeButtons.values()])
                    control.disabled = true;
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
