"use strict";

const {element, button} = require("./pvi_browse.js");
const {icon} = require("./vistara_shell.js");
const {monitorNodeRemoval} = require("./util/views.js");

function watchContinuation(sentinel, load, root = null) {
    const observer = new IntersectionObserver(entries => {
        if (entries.some(entry => entry.isIntersecting) && sentinel.isConnected && sentinel.getClientRects().length) load();
    }, {root, rootMargin: "0px 0px 120px"});
    monitorNodeRemoval(sentinel, () => observer.disconnect());
    return function watch(active) {
        observer.unobserve(sentinel);
        sentinel.hidden = !active;
        if (active) observer.observe(sentinel);
    };
}

function galleryControls(grid, {detail = false, scrollRoot = null, tileSelector = ".pvi-library-tile", onLayout} = {}) {
    const sizeKey = "pvi-thumbnail-size";
    const layoutKey = detail ? "pvi-tags-gallery-layout" : "pvi-gallery-layout";
    const sizeLabel = element("label", "", {class: "vistara-thumbnail-size", title: "缩略图大小"});
    const size = element("input", "", {type: "range", min: "80", max: "320", step: "8",
        "aria-label": "缩略图大小", title: "在图片区按 Ctrl 并滚动滚轮也可调整"});
    sizeLabel.append(icon("picture-o"), size);
    size.value = localStorage.getItem(sizeKey) || "160";
    const layouts = {original: ["原图比例", "align-justify"], masonry: ["瀑布流", "columns"],
        uniform: ["规整网格", "th"]};
    if (detail) layouts.detail = ["详情列表", "list"];
    const modes = element("div", "", {class: "vistara-layout-modes", role: "group", "aria-label": "预览布局"});
    const saved = localStorage.getItem(layoutKey);
    let mode = Object.keys(layouts).includes(saved) ? saved : "uniform";
    for (const [key, [label, symbol]] of Object.entries(layouts)) {
        const control = button("", () => {
            mode = key;
            localStorage.setItem(layoutKey, key);
            resize();
        }, label);
        control.dataset.layoutMode = key;
        control.append(icon(symbol));
        modes.append(control);
    }
    function resize(anchor) {
        if (onLayout) {
            onLayout(applyGeometry, anchor);
            return;
        }
        const before = anchor && anchor.getBoundingClientRect().top;
        applyGeometry();
        if (anchor) {
            const delta = anchor.getBoundingClientRect().top - before;
            if (scrollRoot && getComputedStyle(scrollRoot).overflowY === "auto") scrollRoot.scrollTop += delta;
            else window.scrollBy(0, delta);
        }
    }
    function applyGeometry() {
        grid.style.setProperty("--tile-size", size.value + "px");
        grid.classList.toggle("pvi-original-ratio", mode === "original");
        grid.classList.toggle("vistara-masonry", mode === "masonry");
        grid.classList.toggle("vistara-detail-list", mode === "detail");
        for (const control of modes.children) {
            control.setAttribute("aria-pressed", String(control.dataset.layoutMode === mode));
        }
        size.setAttribute("aria-valuetext", size.value + " 像素");
    }
    applyGeometry();
    size.addEventListener("input", () => {
        resize();
        localStorage.setItem(sizeKey, size.value);
    });
    grid.addEventListener("wheel", event => {
        if (!event.ctrlKey || !event.deltaY) return;
        event.preventDefault();
        size.value = Number(size.value) - Math.sign(event.deltaY) * 8;
        resize(event.target.closest(tileSelector));
        localStorage.setItem(sizeKey, size.value);
    }, {passive: false});
    return {modes, sizeLabel};
}

module.exports = {galleryControls, watchContinuation};
