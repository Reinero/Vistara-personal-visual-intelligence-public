"use strict";

const router = require("./router.js");
const {element, button} = require("./pvi_browse.js");
const {call} = require("./pvi_workstation.js");
const {icon} = require("./vistara_shell.js");

const sections = {
    favorites: ["我的收藏", "heart-o"],
    rated: ["已评分图片", "star-o"],
    history: ["评分历史", "history"],
};
const format = value => Number.isFinite(value) ? value.toLocaleString("zh-CN") : "";

function mount(panel, header, state, go, dateControls) {
    const view = state.view || "favorites";
    const badges = new Map();
    const nav = element("nav", "", {class: "pvi-mine-views vistara-mine-nav", "aria-label": "我的空间导航"});
    for (const [key, [label, glyph]] of Object.entries(sections)) {
        const link = button(label, () => go({
            view: key, sort: "recent", rating: null, history_start: null, history_before: null,
            personal_album: null,
        }));
        link.setAttribute("aria-pressed", String(key === view && !state.personal_album));
        const badge = element("span", "", {class: "vistara-tag-count", "aria-hidden": "true"});
        badges.set(key, badge);
        link.prepend(icon(glyph));
        link.append(badge);
        nav.append(link);
    }
    const pageTitle = element("h1", sections[view][0]);
    const options = element("div", "", {class: "vistara-mine-options"});
    header.prepend(pageTitle);
    header.append(options);
    panel.append(nav);

    const albumSection = element("section", "", {class: "vistara-mine-albums", "aria-label": "个人精选集"});
    const albumHeader = element("header");
    const albumList = element("div");
    const albumStatus = element("small", "", {role: "status"});
    const create = element("form", "", {class: "vistara-album-create", hidden: ""});
    const name = element("input", "", {required: "", maxlength: "100", placeholder: "精选集名称", "aria-label": "精选集名称"});
    const save = element("button", "创建", {type: "submit"});
    const add = button("+", () => {
        create.hidden = !create.hidden;
        add.setAttribute("aria-expanded", String(!create.hidden));
        if (!create.hidden) name.focus();
    }, "新建精选集");
    add.setAttribute("aria-expanded", "false");
    create.append(name, save);
    albumHeader.append(element("h3", "个人精选集"), add);
    albumSection.append(albumHeader, create, albumStatus, albumList);
    panel.append(albumSection);

    let albumCursor, albumGeneration = 0;
    const moreAlbums = button("更多精选集", () => loadAlbums(true));
    async function loadAlbums(append = false) {
        const request = ++albumGeneration;
        moreAlbums.disabled = true;
        try {
            const reply = await call("personal_albums", null, {}, {cursor: append ? albumCursor : "", limit: 30});
            if (!panel.isConnected || request !== albumGeneration) return;
            if (!append) albumList.replaceChildren();
            moreAlbums.remove();
            for (const item of reply.items) {
                const control = button(item.name, () => go({
                    view: "favorites", personal_album: item.album_id, rating: null,
                    history_start: null, history_before: null,
                }));
                control.title = item.name;
                control.prepend(icon("folder-o"));
                control.append(element("span", format(item.visible_count), {class: "vistara-tag-count", "aria-hidden": "true"}));
                control.setAttribute("aria-pressed", String(state.personal_album === item.album_id));
                albumList.append(control);
            }
            albumCursor = reply.next_cursor;
            if (albumCursor) albumList.append(moreAlbums);
            albumStatus.textContent = albumList.childElementCount ? "" : "尚无精选集";
        } catch (error) {
            if (request === albumGeneration) albumStatus.textContent = error.message;
        } finally {
            if (request === albumGeneration) moreAlbums.disabled = false;
        }
    }
    create.addEventListener("submit", async event => {
        event.preventDefault();
        if (!name.value.trim() || save.disabled) return;
        save.disabled = true;
        try {
            const album = await call("personal_album_create", null, {name: name.value.trim()});
            if (!panel.isConnected) return;
            go({view: "favorites", personal_album: album.album_id, rating: null, history_start: null, history_before: null});
        } catch (error) {
            albumStatus.textContent = error.message;
        } finally { save.disabled = false; }
    });
    loadAlbums();

    const pulse = element("section", "", {class: "vistara-mine-pulse", "aria-label": "个人图库统计"});
    const totals = element("div");
    const distribution = element("div", "", {class: "vistara-rating-distribution"});
    pulse.append(element("h3", "收藏与评分"), totals, distribution);
    panel.append(pulse);

    const quick = new Map();
    if (view !== "favorites") {
        const ratings = element("div", "", {class: "vistara-option-group", role: "group", "aria-label": "星级筛选"});
        for (const score of [0, 5, 4, 3, 2, 1]) {
            const display = score ? score + " 星" : "全部星级";
            const chip = button(display, () => go({rating: score || null}));
            chip.setAttribute("aria-pressed", String(score === (state.rating || 0)));
            quick.set(score, chip);
            ratings.append(chip);
        }
        options.append(ratings);
    }
    if (view === "rated") {
    }
    if (view === "history") {
        const dates = element("details", "", {class: "vistara-mine-dates"});
        dates.append(element("summary", "历史日期"));
        dateControls(dates, state.history_start, state.history_before, (start, before) => go({history_start: start, history_before: before}));
        if (state.history_start) dates.append(button("清除历史日期", () => go({history_start: null, history_before: null})));
        options.append(dates);
    }

    return ({summary, album_name: albumName}) => {
        if (albumName) pageTitle.textContent = albumName;
        if (!summary) return;
        for (const [key, badge] of badges) badge.textContent = format(summary[key]);
        totals.replaceChildren(...[["已收藏", summary.favorites], ["已评分", summary.rated]].map(([label, count]) => {
            const item = element("span", label);
            item.prepend(element("strong", format(count)));
            return item;
        }));
        distribution.replaceChildren();
        const peak = Math.max(1, ...summary.stars);
        for (let score = 5; score >= 1; score--) {
            const count = summary.stars[score - 1];
            const bar = button("", () => go({view: "rated", rating: score, personal_album: null, history_start: null, history_before: null}),
                score + " 星 · " + count + " 张");
            const meter = element("progress", "", {value: String(count), max: String(peak), "aria-hidden": "true"});
            bar.append(element("span", score + " ★"), meter, element("span", format(count)));
            distribution.append(bar);
            if (view === "rated") {
                const chip = quick.get(score);
                const label = score + " 星 · " + format(count);
                chip.textContent = label;
                chip.setAttribute("aria-label", label);
            }
        }
    };
}

function empty(state) {
    const view = state.view || "favorites";
    const copy = state.personal_album
        ? ["这个精选集还没有图片", "打开一张图片，即可从详情将它添加到精选集。"]
        : view === "favorites"
            ? ["还没有收藏任何图片", "打开图片详情，点击收藏后就会出现在这里。"]
            : view === "rated"
                ? [state.rating ? "这个星级还没有图片" : "还没有评分图片", "可以切换星级，或在图片详情给作品评分。"]
                : ["没有评分变动记录", state.history_start || state.rating
                    ? "试试调整日期或星级范围。" : "给图片评分或修改评分后，变动会按日期显示在这里。"];
    const host = element("div", "", {class: "vistara-empty vistara-mine-empty"});
    const card = element("div");
    card.append(icon(sections[view][1]), element("h2", copy[0]), element("p", copy[1]));
    if (view === "favorites") card.append(button("浏览图库", () => router.show("/")));
    host.append(card);
    return host;
}

function assignControl(assetId) {
    const control = button("加入精选集", () => open().catch(error => { status.textContent = error.message; }));
    control.prepend(icon("bookmark-o"));
    const panel = element("div", "", {class: "vistara-detail-album"});
    const status = element("small", "", {role: "status"});
    panel.append(control, status);
    async function open() {
        control.disabled = true;
        const dialog = element("dialog", "", {class: "pvi-tag-dialog vistara-album-dialog", "aria-label": "加入精选集"});
        let busy = false;
        const list = element("div");
        const note = element("p", "正在读取…", {role: "status"});
        const close = button("关闭", () => dialog.close());
        dialog.append(element("h2", "加入精选集"), list, note, close);
        dialog.addEventListener("cancel", event => { if (busy) event.preventDefault(); });
        dialog.addEventListener("close", () => {
            dialog.remove();
            if (control.isConnected) { control.disabled = false; control.focus(); }
        });
        document.body.append(dialog);
        dialog.showModal();
        try {
            let cursor;
            const more = button("更多精选集", () => load().catch(error => { note.textContent = error.message; }));
            async function load() {
                const reply = await call("personal_albums", null, {}, {cursor: cursor || "", limit: 30});
                if (!dialog.open) return;
                more.remove();
                for (const item of reply.items) {
                    const add = button(item.name, async () => {
                        if (busy) return;
                        busy = true;
                        close.disabled = true;
                        add.disabled = true;
                        note.textContent = "正在加入精选集…";
                        try {
                            await attachAsset(item.album_id, assetId);
                            status.textContent = "已加入「" + item.name + "」";
                            dialog.close();
                        } catch (error) {
                            note.textContent = error.message;
                            add.disabled = false;
                        } finally { busy = false; close.disabled = false; }
                    });
                    list.append(add);
                }
                cursor = reply.next_cursor;
                if (cursor) list.append(more);
                note.textContent = list.childElementCount ? "" : "可先在「我的」创建精选集。";
            }
            await load();
        } catch (error) { note.textContent = error.message; }
    }
    return panel;
}

async function attachAsset(albumId, assetId) {
    async function waitFor(action, identity) {
        for (let read = 0; read < 80; read++) {
            const data = await call(action, identity);
            if (!["QUEUED", "RUNNING", "PREPARING"].includes(data.state)) return data;
            await new Promise(resolve => setTimeout(resolve, 500));
        }
        throw new Error("后台任务仍在进行，请稍后从「我的」查看。");
    }
    const [album, catalog] = await Promise.all([
        call("personal_album_members", albumId, {}, {visibility: "ALL_IDENTITIES", limit: 1}),
        call("personal_album_selection_basis", null, {limit: 1}),
    ]);
    const pending = await call("personal_album_selection", null, {
        scope: "EXPLICIT_IDS", query: {}, asset_ids: [assetId], expected_store_id: catalog.store_id,
        expected_catalog_revision: catalog.catalog, expected_asset_user_revision: catalog.asset_user,
    });
    const selection = await waitFor("personal_album_selection_state", pending.selection_id);
    if (selection.state !== "READY") throw new Error("图片已不可用，或精选集状态已变化。");
    const batch = await call("personal_album_batch", null, {
        album_id: albumId, expected_album_revision: album.album_revision, selection_id: selection.selection_id,
        snapshot_checksum: selection.snapshot_checksum, expected_selection_revision: selection.revision, operation: "ADD",
    });
    const result = await waitFor("personal_album_batch_state", batch.batch_id);
    if (result.state !== "SUCCEEDED") throw new Error("加入失败，请核对图片与精选集状态。");
}

module.exports = {mount, empty, assignControl};
