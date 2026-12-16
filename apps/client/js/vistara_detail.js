"use strict";

const {element, button, get, homeUrl} = require("./pvi_browse.js");
const router = require("./router.js");
const {icon} = require("./vistara_shell.js");
const {call} = require("./pvi_workstation.js");
const {originalSupported} = require("./pvi_detail_preview.js");
const settings = require("./models/settings.js");
const {monitorNodeRemoval} = require("./util/views.js");

function withIcon(control, name) {
    control.prepend(icon(name));
    return control;
}

function fileInfo(post) {
    const card = element("section", "", {class: "vistara-inspector-card vistara-file-info", "aria-label": "文件信息"});
    const status = element("small", "", {role: "status"});
    const details = element("dl");
    const {canvasWidth: width, canvasHeight: height, fileSize, mimeType} = post;
    const format = mimeType.split("/").pop().replace("vnd.adobe.photoshop", "PSD / PSB").toUpperCase();
    const bytes = fileSize >= 1024 ** 2 ? (fileSize / 1024 ** 2).toFixed(1) + " MiB"
        : Math.round(fileSize / 1024) + " KiB";
    let proportion = "—";
    if (width && height) {
        if (width === height) proportion = "方图 · 1 : 1";
        else if (width < height) proportion = "竖图 · 1 : " + (height / width).toFixed(2);
        else proportion = "横图 · " + (width / height).toFixed(2) + " : 1";
    }
    const sizes = [
        ["像素尺寸", width + " × " + height + " px"], ["文件体积", bytes],
        ["图像格式", format], ["画面比例", proportion],
    ];
    for (const [label, value] of sizes) {
        const block = element("div");
        block.append(element("dt", label), element("dd", value));
        details.append(block);
    }
    const heading = element("header");
    heading.append(element("h2", "文件信息"), element("span", format, {class:"vistara-detail-badge"}));
    const people = peopleInfo(post.id);
    card.append(heading, details, status, people);
    call("files", post.id).then(result => {
        if (!card.isConnected) return;
        if (result.digikam_ratings && result.digikam_ratings.length) {
            const row = element("div");
            row.append(element("dt", "digiKam 评分"),
                element("dd", result.digikam_ratings.map(value => value + " 星").join("、")));
            details.append(row);
        }
        const commentNames = {1: "digiKam 说明", 2: "digiKam 简介", 3: "digiKam 标题"};
        for (const comment of result.digikam_comments || []) {
            const row = element("div");
            const body = element("dd", comment.body, {class: "vistara-source-description"});
            const source = [comment.language, comment.author, comment.comment_date].filter(Boolean).join(" · ");
            if (source) body.append(element("small", source, {class: "vistara-source-attribution"}));
            row.append(element("dt", commentNames[comment.kind]), body);
            details.append(row);
        }
        const file = result.files[0];
        if (!file) return;
        const row = element("div", "", {class: "vistara-detail-path"});
        const label = element("span", file.path, {title: file.path});
        const copy = button("复制路径", () => navigator.clipboard.writeText(file.path)
            .then(() => { status.textContent = "已复制路径"; })
            .catch(() => { status.textContent = "无法访问剪贴板"; }));
        const reveal = button("定位", () => call("reveal", post.id, {file_id: file.file_id})
            .catch(error => { status.textContent = error.message; }), "在文件管理器中定位原图");
        row.append(withIcon(label, "folder-o"), reveal, copy);
        card.insertBefore(row, status);
    }).catch(error => { if (card.isConnected) status.textContent = error.message; });
    return card;
}

function peopleInfo(assetId) {
    const panel = element("section", "", {class:"vistara-detail-people", "aria-label":"人物"});
    const list = element("div", "", {class:"vistara-detail-faces"});
    const status = element("small", "正在读取人物…", {role:"status"});
    const badge = element("span", "", {class:"vistara-detail-badge", hidden:""});
    const heading = element("header");
    heading.append(element("h3", "人物"), badge);
    panel.append(heading, list, status);
    let state, busy = false;
    const read = () => get("pvi/people-asset/" + assetId, {});
    const failure = error => { if (panel.isConnected) status.textContent = error.message; };

    function render(data, marked) {
        state = data;
        badge.hidden = !data.faces.length;
        badge.textContent = data.faces.length;
        status.textContent = data.faces.length ? "" : data.scanned ? "这张图未识别到人脸" : "这张图尚未扫描人物";
        const tiles = data.faces.map((face, index) => {
            const title = face.name || "未命名人物 " + (index + 1);
            const picture = element("img", "", {src:"/api/pvi/portrait/" + encodeURIComponent(face.id), alt:""});
            const labels = element("span", "", {class:"vistara-detail-face-name"});
            labels.append(element("small", face.name ? "已标记" : "人物识别"), element("strong", title));
            if (face.group) {
                const link = element("a", "", {href:homeUrl({tab:"people", person:face.group}), class:"vistara-detail-face-link"});
                link.append(picture, labels, icon("angle-right"));
                if (face.id === marked) link.dataset.marked = "true";
                return link;
            }
            const row = element("div", "", {class:"vistara-detail-face-row"});
            const form = element("form", "", {class:"vistara-face-name-editor", hidden:""});
            const input = element("input", "", {type:"text", class:"vistara-face-name-input", maxlength:"120", placeholder:"输入人物名称",
                "aria-label":"输入第 "+(index+1)+" 张人脸的人物名称", autocomplete:"off"});
            const submit = element("button", "保存", {type:"submit", disabled:""});
            const matches = element("div", "", {class:"vistara-people-name-matches", hidden:"",
                role:"group", "aria-label":"已保存人物组候选"});
            let lookup = 0, timer;
            function clearMatches() {
                clearTimeout(timer);
                lookup++;
                matches.replaceChildren();
                matches.hidden = true;
            }
            const toggle = button("标记", () => {
                form.hidden = !form.hidden;
                toggle.setAttribute("aria-expanded", String(!form.hidden));
                if (!form.hidden) input.focus();
                else clearMatches();
            }, "标记 " + title);
            toggle.setAttribute("aria-expanded", "false");
            const summary = element("div", "", {class:"vistara-detail-face-summary"});
            summary.append(picture, labels, toggle);
            form.append(input, submit, matches);
            row.append(summary, form);
            input.addEventListener("input", () => {
                const q = input.value.trim();
                submit.disabled = !q;
                clearMatches();
                if (!q) return;
                const request = lookup;
                timer = setTimeout(async () => {
                    try {
                        const {items} = await get("pvi/people-group-names", {q});
                        if (request !== lookup || !form.isConnected || form.hidden) return;
                        matches.replaceChildren(...items.map(name => button(name, () => {
                            input.value = name;
                            submit.disabled = false;
                            clearMatches();
                            input.focus();
                        })));
                        matches.hidden = !items.length;
                    } catch (_) {
                        // Name suggestions are optional. The draft can still be saved.
                    }
                }, 140);
            });
            form.addEventListener("submit", async event => {
                event.preventDefault();
                const name = input.value.trim();
                if (busy || !name) return;
                clearMatches();
                busy = input.disabled = submit.disabled = true;
                status.textContent = "正在保存…";
                try {
                    await call("people_edit", null, {action:"assign", version:state.version, face:face.id, name});
                    const fresh = await read();
                    if (!panel.isConnected) return;
                    render(fresh, face.id);
                    const link = list.querySelector("[data-marked]");
                    if (link) link.focus();
                    status.textContent = "已保存";
                } catch (error) {
                    // Refresh the revision while keeping the user's draft available to retry.
                    try { state = await read(); } catch (_) {}
                    failure(error);
                } finally {
                    busy = input.disabled = false;
                    submit.disabled = !input.value.trim();
                }
            });
            return row;
        });
        list.replaceChildren(...tiles);
    }
    read().then(data => { if (panel.isConnected) render(data); }).catch(failure);
    return panel;
}

function structure(root, ctx) {
    const content = root.querySelector(".content");
    const inspector = root.querySelector(".sidebar");
    const viewport = root.querySelector(".post-container");
    const imageError = root.querySelector(".pvi-image-error");
    const title = root.querySelector("h1");
    const back = root.querySelector(".pvi-return");
    const legacyNav = inspector.querySelector("nav.buttons");
    legacyNav.remove();
    root.classList.add("vistara-detail");
    root.dataset.psd = String(ctx.post.assetFormat === "PSD" || /\.psd$/i.test(ctx.post.displayName));
    inspector.id = "vistara-detail-inspector";
    inspector.setAttribute("aria-label", "图片信息栏");
    const header = element("header", "", {class: "vistara-detail-header"});
    const headLeft = element("div", "", {class: "vistara-detail-identity"});
    const headRight = element("div", "", {class: "vistara-detail-actions"});
    const feedback = element("span", "", {class: "vistara-detail-announcement", role: "status"});
    title.title = ctx.post.displayName;
    const copy = withIcon(button("", () => navigator.clipboard.writeText(ctx.post.displayName)
        .then(() => { feedback.textContent = "已复制文件名"; })
        .catch(() => { feedback.textContent = "无法访问剪贴板"; }), "复制文件名"), "copy");
    headLeft.append(back, title, copy);
    const positionBadge = element("span", "", {class: "vistara-detail-index", hidden:""});
    headLeft.append(positionBadge);
    if (originalSupported(ctx.post)) {
        const original = element("a", "查看原图", {href: ctx.post.contentUrl, target: "_blank", rel: "noreferrer",
            class: "vistara-detail-original"});
        headRight.append(withIcon(original, "external-link"));
    }
    const stage = element("section", "", {class: "vistara-detail-stage", "aria-label": "图片画布"});
    const body = element("div", "", {class: "vistara-detail-body"});
    const film = element("nav", "", {id: "vistara-detail-film", class: "vistara-detail-film", "aria-label": "相邻图片底片条"});
    const overlay = element("div", "", {class: "vistara-detail-overlay"});
    const dimensions = element("span", ctx.post.canvasWidth + " × " + ctx.post.canvasHeight,
        {class: "vistara-detail-dimensions"});
    const help = element("dialog", "", {class: "pvi-tag-dialog", "aria-label": "看图快捷键"});
    help.append(element("h2", "看图快捷键"), element("p", "← / → 翻图 · 0 适应全图 · 1 原尺寸 · +/- 缩放"),
        element("p", "I 信息栏 · B 画布底色 · F 收藏 · Esc 返回"), button("关闭", () => help.close()));
    overlay.append(dimensions, withIcon(button("快捷键", () => help.showModal()), "keyboard-o"));
    stage.append(viewport, overlay, imageError, help);
    content.prepend(stage, film);
    body.append(content, inspector);
    header.append(headLeft, headRight, feedback);
    root.prepend(header, body);

    const inspectorToggle = withIcon(button("信息栏", () => showInspector(inspector.hidden)), "columns");
    inspectorToggle.setAttribute("aria-controls", inspector.id);
    const inspectorBack = button("关闭信息栏", () => {
        showInspector(false);
        inspectorToggle.focus();
    });
    inspectorBack.className = "vistara-detail-inspector-close";
    inspector.prepend(inspectorBack);
    headRight.append(inspectorToggle);
    function showInspector(open) {
        inspector.hidden = !open;
        inspectorToggle.setAttribute("aria-expanded", String(open));
    }
    showInspector(!matchMedia("(max-width: 800px)").matches && sessionStorage.getItem("pvi-detail-inspector") !== "closed");
    inspectorToggle.addEventListener("click", () => {
        if (!matchMedia("(max-width: 800px)").matches) {
            sessionStorage.setItem("pvi-detail-inspector", inspector.hidden ? "closed" : "open");
        }
    });
    return {stage, viewport, film, inspectorToggle, back, dimensions, positionBadge};
}

let relativeNavigation = null;
let relativeView = null;
let opening = null;

function beginNavigation(route, editMode) {
    const old = document.querySelector(".post-view");
    if (old) old.inert = true;
    if (!editMode && !relativeView) opening = {route, steps: []};
}

function commitNavigation(route) {
    const target = new URL(route.canonicalPath, location.href);
    const matches = () => location.pathname === target.pathname && location.search === target.search;
    // Never present a new editable view when history writes are being
    // throttled. Only a still-current intent may retry or replace a route.
    const push = route.pendingPost || (relativeNavigation && relativeNavigation.route === route);
    function commit() {
        if (router.ctx !== route) return false;
        if (!matches()) {
            try {
                if (push) route.pushState();
                else route.replaceState();
            } catch (error) {
                if (error.name !== "SecurityError") throw error;
            }
        }
        return matches();
    }
    if (commit()) return true;
    return new Promise(resolve => {
        let remaining = 40;
        function retry() {
            if (router.ctx !== route) return resolve(false);
            if (commit()) return resolve(true);
            if (--remaining) setTimeout(retry, 250);
            else {
                resolve(false);
                location.replace(route.canonicalPath);
            }
        }
        setTimeout(retry, 100);
    });
}

let filmWheelAt = -Infinity;

router.exit(null, (_, next) => {
    opening = null;
    if (!relativeNavigation || !relativeNavigation.dispatching) {
        if (relativeNavigation) clearTimeout(relativeNavigation.timer);
        relativeNavigation = null;
        relativeView = null;
    }
    next();
});

document.addEventListener("keydown", event => {
    if ((!relativeView && (!opening || opening.route !== router.ctx)) || event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey
        || !settings.get().keyboardShortcuts || document.querySelector("dialog[open]")
        || (event.target instanceof Element
            && event.target.closest("input, textarea, select, [contenteditable]:not([contenteditable=false])"))) return;
    const backward = event.key === "ArrowLeft" || event.key === "a";
    if (!backward && event.key !== "ArrowRight" && event.key !== "d") return;
    event.preventDefault();
    const step = backward ? -1 : 1;
    if (relativeView) stepRelative(relativeView, step, event.repeat);
    else if (opening.steps.length < 2048) opening.steps.push(step);
}, true);

function skipIntermediate(route, around, id) {
    const intent = relativeNavigation;
    if (!around || !intent || intent.route !== route || !intent.loading || !intent.pending) return false;
    // Use the checked adjacent result to fold key repeats. Never build a page
    // or issue media requests for a target the user has already passed.
    intent.loading = false;
    intent.position = around.position;
    advanceRelative(intent, {post: {id}, parameters: route.parameters, filmstrip: around.filmstrip,
        nextPostId: around.next && around.next.id, prevPostId: around.prev && around.prev.id,
        getPostUrl: intent.view.getPostUrl});
    return router.ctx !== route;
}

function advanceRelative(intent, view = intent.view) {
    if (relativeNavigation !== intent || intent.loading || router.ctx !== intent.route) return;
    if (intent.timer) return;
    const direction = Math.sign(intent.pending);
    const strip = view.filmstrip || [];
    const current = strip.indexOf(view.post.id);
    const destination = Math.max(0, Math.min(strip.length - 1, current + intent.pending));
    const jump = current >= 0 && destination !== current;
    const id = direction && (jump ? strip[destination] : direction > 0 ? view.nextPostId : view.prevPostId);
    if (!id) {
        relativeNavigation = null;
        return;
    }
    const steps = jump ? destination - current : direction;
    intent.pending -= steps;
    if (Number.isInteger(intent.position)) intent.position += steps;
    intent.loading = intent.dispatching = true;
    try {
        // History follows a committed view, never an intermediate intent.
        intent.route = router.show(view.getPostUrl(id, view.parameters), undefined, false);
    } finally {
        intent.dispatching = false;
    }
}

function stepRelative(view, direction, repeated = false) {
    const route = router.ctx;
    if (!relativeNavigation || relativeNavigation.route !== route || relativeNavigation.view !== view) {
        relativeNavigation = {view, route, loading: false, dispatching: false, position: view.position, pending: 0};
    }
    const intent = relativeNavigation;
    intent.pending += direction;
    if (Number.isInteger(intent.position) && Number.isInteger(view.totalCount) && view.totalCount > 0) {
        const target = Math.max(0, Math.min(view.totalCount - 1, intent.position + intent.pending));
        intent.pending = target - intent.position;
    }
    if (repeated && !intent.loading && !intent.timer) {
        // Bound dispatch frequency during OS key repeat. Retain every step
        // in the clamped target and flush the last one even after key-up.
        intent.timer = setTimeout(() => {
            intent.timer = null;
            advanceRelative(intent);
        }, 135);
    } else advanceRelative(intent);
}

function cancelRelative() {
    opening = null;
    if (relativeNavigation && relativeNavigation.route === router.ctx) {
        clearTimeout(relativeNavigation.timer);
        relativeNavigation = null;
    }
}

function connect(root, layout, control, ctx, previous, next) {
    const route = router.ctx;
    const {stage, viewport, film, inspectorToggle, back, dimensions, positionBadge} = layout;
    const supported = originalSupported(ctx.post);
    const fitModes = {"fit-both": "适应全图", "fit-width": "适宽", "fit-height": "适高", "fit-original": "1:1 原图"};
    const fitActions = {"fit-both": "fitBoth", "fit-width": "fitWidth", "fit-height": "fitHeight", "fit-original": "fitOriginal"};
    const preferred = settings.get().fitMode;
    let fit = Object.keys(fitModes).includes(preferred) && (supported || preferred !== "fit-original") ? preferred : "fit-both";
    let scale = 1, x = 0, y = 0, drag = null;
    const hud = element("div", "", {class: "vistara-detail-hud", "aria-label": "画布控制"});
    const zoom = button("100%", () => applyFit("fit-both"), "重置缩放");
    const fits = element("div", "", {class: "vistara-detail-fit", role: "group", "aria-label": "图片适应方式"});
    for (const [key, label] of Object.entries(fitModes)) {
        const item = button(label, () => applyFit(key));
        item.dataset.fit = key;
        item.disabled = key === "fit-original" && !supported;
        if (item.disabled) item.title = "此文件使用适屏预览";
        fits.append(item);
    }
    const backgrounds = ["theme", "dark", "checker"];
    const backgroundLabels = {"theme": "主题", "dark": "暗房", "checker": "棋盘"};
    let background = sessionStorage.getItem("pvi-detail-background");
    if (!backgrounds.includes(background)) background = "theme";
    const backdrop = element("div", "", {class:"vistara-detail-backdrops", role:"group", "aria-label":"画布底色"});
    const changeBackdrop = value => {
        background = value;
        sessionStorage.setItem("pvi-detail-background", value);
        stage.dataset.backdrop = value;
        for (const choice of backdrop.children) choice.setAttribute("aria-pressed", String(choice.dataset.backdrop === value));
    };
    for (const value of backgrounds) {
        const choice = button(backgroundLabels[value], () => changeBackdrop(value));
        choice.dataset.backdrop = value;
        choice.prepend(element("span", "", {class:"vistara-backdrop-swatch", "aria-hidden":"true"}));
        backdrop.append(choice);
    }
    changeBackdrop(background);

    const filmToggle = withIcon(button("底片条", () => showFilm(film.hidden)), "film");
    filmToggle.setAttribute("aria-controls", film.id);
    // The strip owns no access rights. Only the current, visible strip
    // requests its thumbnails. Keep the buttons usable during key repeat.
    const thumbnails = [];
    function loadFilm() {
        if (film.hidden || !root.isConnected || router.ctx !== route) return;
        for (const [image, src] of thumbnails.splice(0)) image.src = src;
    }
    film.addEventListener("pointerenter", loadFilm);
    film.addEventListener("focusin", loadFilm);
    function showFilm(open) {
        film.hidden = !open;
        if (open) loadFilm();
        filmToggle.setAttribute("aria-expanded", String(open));
        sessionStorage.setItem("pvi-detail-film", open ? "open" : "closed");
    }
    showFilm(sessionStorage.getItem("pvi-detail-film") !== "closed");
    const items = element("div", "", {class:"vistara-detail-film-items"});
    const loading = element("p", "", {class:"pvi-detail-neighbor-progress", role:"status"});
    loading.append(element("span","正在加载相邻图片…"),
        element("progress","",{"aria-label":"正在加载相邻图片"}));
    film.append(loading, items);
    function showNeighbors() {
        const strip = ctx.filmstrip && ctx.filmstrip.length ? ctx.filmstrip : [ctx.post.id];
        strip.forEach((id, index) => {
            const current = id === ctx.post.id;
            const position = (ctx.filmstripStart || 0) + index + 1;
            const label = "第 " + position + " 张" + (current ? " · 当前图片" : "");
            const navigate = ctx.editMode ? ctx.getPostEditUrl : ctx.getPostUrl;
            const item = current ? element("div", "", {"aria-current":"true", title:label})
                : button("", () => router.show(navigate(id, ctx.parameters)), "底片 · " + label);
            const thumbnail = element("img", "", {alt:"", decoding:"async", fetchpriority:"low"});
            thumbnails.push([thumbnail, "/media/" + encodeURIComponent(id) + "/thumbnail"]);
            thumbnail.addEventListener("load", () => {
                const ratio = thumbnail.naturalWidth / thumbnail.naturalHeight;
                item.style.setProperty("--film-width", Math.round(51 * Math.max(.78, Math.min(1.8, ratio))) + "px");
            });
            item.append(thumbnail, element("span", position, {class:"vistara-film-number"}));
            items.append(item);
        });
        requestAnimationFrame(() => {
            const item = items.querySelector("[aria-current]");
            if (film.scrollWidth > film.clientWidth && item) film.scrollLeft = item.offsetLeft - (film.clientWidth - item.offsetWidth) / 2;
        });
    }
    if (!ctx.editMode) {
        let distance = 0;
        film.addEventListener("wheel", event => {
            if (event.ctrlKey || !event.deltaY || Math.abs(event.deltaY) < Math.abs(event.deltaX)) return;
            event.preventDefault();
            const now = performance.now();
            if (now - filmWheelAt < 130) return;
            const delta = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? 120 : 1);
            if (distance * delta < 0) distance = 0;
            distance += delta;
            if (Math.abs(distance) < 24) return;
            filmWheelAt = now;
            stepRelative(ctx, Math.sign(distance));
            distance = 0;
        }, {passive:false});
    }
    const left = withIcon(button("", previous, "上一张"), "angle-left");
    const right = withIcon(button("", next, "下一张"), "angle-right");
    left.className = "vistara-detail-arrow detail-previous";
    right.className = "vistara-detail-arrow detail-next";
    left.disabled = right.disabled = true;
    stage.append(left, right);
    ctx.navigation.then(around => {
        if (!root.isConnected || router.ctx !== route) return;
        if (!around) {
            loading.textContent = "相邻图片暂不可用。";
            cancelRelative();
            return;
        }
        loading.remove();
        ctx.prevPostId = around.prev && around.prev.id;
        ctx.nextPostId = around.next && around.next.id;
        ctx.position = around.position;
        ctx.totalCount = around.total_count;
        ctx.filmstrip = around.filmstrip;
        ctx.filmstripStart = around.filmstrip_start;
        if (Number.isInteger(ctx.position) && ctx.totalCount > 0) {
            positionBadge.textContent = (ctx.position + 1) + " / " + ctx.totalCount;
            positionBadge.hidden = false;
        }
        left.disabled = !ctx.prevPostId;
        right.disabled = !ctx.nextPostId;
        showNeighbors();
        if (!film.hidden) {
            const timer = setTimeout(loadFilm, 360);
            monitorNodeRemoval(film, () => clearTimeout(timer));
        }
        relativeView = ctx.editMode ? null : ctx;
        if (opening && opening.route === route && relativeView) {
            const steps = opening.steps;
            opening = null;
            // Replay boundary clamps in order, then move once to the final
            // target. A left press at the start cannot eat a later right press.
            let target = ctx.position;
            for (const step of steps) target = Math.max(0, Math.min(ctx.totalCount - 1, target + step));
            if (target !== ctx.position) {
                stepRelative(ctx, target - ctx.position);
                return;
            }
        }
        const intent = relativeNavigation;
        if (intent && intent.route === route && intent.loading) {
            intent.view = ctx;
            intent.position = ctx.position;
            intent.loading = false;
            queueMicrotask(() => advanceRelative(intent));
        }
    });
    hud.append(button("−", () => zoomBy(1 / 1.2), "缩小"), zoom, button("+", () => zoomBy(1.2), "放大"),
        fits, backdrop, filmToggle);
    stage.append(hud);

    function paint() {
        const picture = viewport.querySelector(".post-content");
        if (!picture) return;
        const w = picture.offsetWidth * scale, h = picture.offsetHeight * scale;
        const maxX = Math.max(0, (w - viewport.clientWidth) / 2);
        const maxY = Math.max(0, (h - viewport.clientHeight) / 2);
        x = Math.max(-maxX, Math.min(maxX, x));
        y = Math.max(-maxY, Math.min(maxY, y));
        viewport.style.setProperty("--viewer-x", x + "px");
        viewport.style.setProperty("--viewer-y", y + "px");
        viewport.style.setProperty("--viewer-scale", scale);
        viewport.classList.toggle("can-pan", maxX + maxY > 0);
        const percent = Math.round(w * 100 / ctx.post.canvasWidth) + "%";
        zoom.textContent = percent;
        dimensions.textContent = ctx.post.canvasWidth + " × " + ctx.post.canvasHeight + "  │  " +
            (scale === 1 ? fitModes[fit] : percent);
        for (const item of fits.children) item.setAttribute("aria-pressed", String(item.dataset.fit === fit && scale === 1));
    }

    function applyFit(nextFit) {
        if (nextFit === "fit-original" && !supported) return;
        fit = nextFit;
        x = y = 0;
        scale = 1;
        control[fitActions[fit]]();
        paint();
    }

    function zoomBy(factor, point) {
        const nextScale = Math.max(.2, Math.min(16, scale * factor));
        if (point) {
            const rect = viewport.getBoundingClientRect();
            const pointX = point.clientX - rect.left - rect.width / 2;
            const pointY = point.clientY - rect.top - rect.height / 2;
            x += (pointX - x) * (1 - nextScale / scale);
            y += (pointY - y) * (1 - nextScale / scale);
        }
        scale = nextScale;
        paint();
    }
    viewport.addEventListener("wheel", event => {
        if (!event.deltaY) return;
        event.preventDefault();
        zoomBy(Math.exp(Math.max(-.5, Math.min(.5, -event.deltaY / 500))), event);
    }, {passive: false});
    viewport.addEventListener("dblclick", () => {
        if (!supported && scale === 1) zoomBy(2);
        else applyFit(fit === "fit-original" || scale !== 1 ? "fit-both" : "fit-original");
    });
    viewport.addEventListener("pointerdown", event => {
        if (event.button !== 0 || !viewport.classList.contains("can-pan")) return;
        drag = {id: event.pointerId, x: event.clientX - x, y: event.clientY - y};
        viewport.setPointerCapture(event.pointerId);
        viewport.classList.add("is-panning");
        event.preventDefault();
    });
    viewport.addEventListener("pointermove", event => {
        if (!drag || drag.id !== event.pointerId) return;
        x = event.clientX - drag.x;
        y = event.clientY - drag.y;
        paint();
    });
    viewport.addEventListener("lostpointercapture", () => {
        drag = null;
        viewport.classList.remove("is-panning");
    });
    viewport.addEventListener("dragstart", event => event.preventDefault());

    const observer = new ResizeObserver(() => {
        control[fitActions[fit]]();
        paint();
    });
    observer.observe(viewport);
    const shortcuts = new Map([
        ["Escape", () => back.click()],
        ["0", () => applyFit("fit-both")],
        ["1", () => applyFit("fit-original")],
        ["+", () => zoomBy(1.2)],
        ["=", () => zoomBy(1.2)],
        ["-", () => zoomBy(1 / 1.2)],
        ["i", () => inspectorToggle.click()],
        ["b", () => changeBackdrop(backgrounds[(backgrounds.indexOf(background) + 1) % backgrounds.length])],
        ["f", () => {
            if (ctx.ensureInspector) ctx.ensureInspector();
            const favorite = root.querySelector(".vistara-rating-favorite");
            if (favorite) favorite.click();
        }],
    ]);
    function onShortcut(event) {
        if (router.ctx !== route || root.inert || !root.isConnected || !settings.get().keyboardShortcuts || event.defaultPrevented
            || event.ctrlKey || event.altKey || event.metaKey || event.isComposing
            || document.querySelector("dialog[open]")
            || (event.target instanceof HTMLElement && (event.target.isContentEditable
                || event.target.closest("input, textarea, select")))) return;
        const action = shortcuts.get(event.key);
        if (action) action();
    }
    document.addEventListener("keydown", onShortcut);
    monitorNodeRemoval(root, () => {
        observer.disconnect();
        document.removeEventListener("keydown", onShortcut);
    });
    applyFit(fit);
}

module.exports = {structure, connect, fileInfo, stepRelative, cancelRelative, skipIntermediate, beginNavigation, commitNavigation};
