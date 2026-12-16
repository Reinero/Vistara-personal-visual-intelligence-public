"use strict";

const {call} = require("./pvi_workstation.js");

const views = new WeakMap();
function currentView(node) {
    const grid = node && node.closest("[data-transfer-grid]");
    return views.get(grid || document.querySelector("[data-transfer-grid]:not([hidden])"));
}
let busy = false;

function attach(grid, scopes, status, emptyScope, people = false) {
    const current = {grid, scopes, status, emptyScope, people, libraries: []};
    grid.dataset.transferGrid = "";
    views.set(grid, current);
    call("libraries").then(reply => {
        current.libraries = reply.items.filter(item => item.enabled);
    }).catch(() => {});
    if (people) return;
    grid.addEventListener("click", event => {
        const tile = event.target.closest(".pvi-library-tile");
        if (!tile) return;
        if (event.ctrlKey || event.metaKey) {
            event.preventDefault();
            event.stopImmediatePropagation();
            tile.toggleAttribute("data-transfer-selected");
            tile.focus({preventScroll:true});
            return;
        }
        for (const row of grid.querySelectorAll("[data-transfer-selected]")) {
            row.removeAttribute("data-transfer-selected");
        }
    }, true);
}

function active(view) {
    return view && view.grid.isConnected && !view.grid.closest("[hidden]");
}

function destination(node) {
    const view = currentView(node);
    if (!active(view) || view.emptyScope() || !view.grid.contains(node)) return null;
    const scopes = view.scopes();
    if (scopes.some(scope => scope.exclude)) return null;
    const ids = [...new Set(scopes.map(scope => scope.library))];
    const group = node.closest("[data-transfer-directory]");
    if (group) {
        const directory = group.dataset.transferDirectory.replaceAll("\\", "/").replace(/\/$/, "");
        const rootOf = library => library.root.replaceAll("\\", "/").replace(/\/$/, "");
        const matching = view.libraries.filter(library => {
            if (ids.length && !ids.includes(library.library_id)) return false;
            const root = rootOf(library);
            const path = directory.toLowerCase();
            return path === root.toLowerCase() || path.startsWith(root.toLowerCase() + "/");
        });
        if (matching.length !== 1) return null;
        const library = matching[0];
        return {library: library.library_id, directory: directory.slice(rootOf(library).length).replace(/^\//, ""),
            name: directory.split("/").pop() || library.display_name};
    }
    if (scopes.length > 1) return null;
    const eligible = scopes.length ? view.libraries.filter(r => r.library_id === scopes[0].library) : view.libraries;
    if (eligible.length !== 1) return null;
    const directory = scopes.length ? scopes[0].directory || "" : "";
    return {library: eligible[0].library_id, directory, name: directory || eligible[0].display_name};
}

function selected(node, additional) {
    const view = currentView(node);
    const personTile = node.closest(".people-photo-tile");
    if (personTile && active(view) && view.people && view.grid.contains(personTile)) {
        if (personTile.classList.contains("is-picked")) {
            return [...new Set([...view.grid.querySelectorAll(".people-photo-tile.is-picked")].map(row => row.dataset.asset))];
        }
        return [personTile.dataset.asset];
    }
    const tile = node.closest(".pvi-library-tile");
    if (tile && view && view.grid.contains(tile) && tile.hasAttribute("data-transfer-selected")) {
        return [...new Set([...view.grid.querySelectorAll("[data-transfer-selected]")].map(row => row.dataset.assetId))];
    }
    return tile ? [tile.dataset.assetId] : additional ? [additional] : [];
}

function show(message, view = currentView()) {
    if (view && view.status && view.status.isConnected) view.status.textContent = message;
}

async function pick(node, asset, mode) {
    const owner = currentView(node);
    const assets = selected(node, asset).filter(Boolean);
    if (!assets.length) return;
    const target = destination(node);
    const selection = target ? {library_id: target.library, directory: node.closest("[data-transfer-directory]") ? target.directory : undefined} : {};
    const {files} = await call("clipboard_write", null, Object.assign({mode, assets}, selection));
    show((mode === "cut" ? "已剪切 " : "已复制 ") + files + " 个原文件", owner);
}

async function paste(target) {
    if (!target || busy) return;
    busy = true;
    const owner = currentView();
    show("正在粘贴到 " + target.name + "…", owner);
    try {
        const result = await call("clipboard_paste", target.library, {directory: target.directory});
        if (result.empty) return show("剪贴板中没有原文件。", owner);
        const failed = [...result.skipped.map(name => name + "（同名或已登记）"),
            ...result.errors.map(item => item.file + "（" + item.reason + "）")];
        show(result.copied + " 个已复制，" + result.moved + " 个已移动" +
             (failed.length ? "；未传输 " + failed.length + " 个：" + failed.slice(0, 5).join("、") : ""), owner);
    } finally {
        busy = false;
    }
}

function editing(node) {
    return !(node instanceof Element) || node.closest("[inert],input,textarea,select,[contenteditable]:not([contenteditable=false])");
}

document.addEventListener("keydown", event => {
    if (editing(event.target) || !(event.ctrlKey || event.metaKey) || event.altKey) return;
    const key = event.key.toLowerCase();
    if ((key === "x" || key === "c") && selected(event.target).length && !String(getSelection() || "")) {
        event.preventDefault();
        pick(event.target, null, key === "x" ? "cut" : "copy").catch(error => show(error.message));
    }
});
document.addEventListener("paste", event => {
    const view = currentView(event.target);
    if (!active(view) || editing(event.target) ||
        (event.target !== document.body && !view.grid.contains(event.target))) return;
    const target = destination(view.grid.contains(event.target) ? event.target : view.grid);
    event.preventDefault();
    if (!target) return show("请选择唯一的合集或路径分组。");
    paste(target).catch(error => show(error.message));
});
module.exports = {attach, destination, pick, paste};
