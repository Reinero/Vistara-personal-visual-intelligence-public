"use strict";

const {element, button, get, termsOf, replaceTerms} = require("./pvi_browse.js");
const {monitorNodeRemoval} = require("./util/views.js");
const {icon} = require("./vistara_shell.js");
const {watchContinuation} = require("./vistara_gallery_controls.js");

const categories = {general: "普通", character: "角色", copyright: "作品", artist: "画师", meta: "元数据", rating: "分级"};
const formats = {"": "全部", PNG: "PNG", JPEG: "JPG", WEBP: "WebP", PSD: "PSD",
    PSB: "PSB", TIFF: "TIFF", BMP: "BMP", GIF: "GIF", AVIF: "AVIF", HEIC: "HEIC", ICO: "ICO", JPEG2000: "JP2"};
const orientations = {"": "全部", portrait: "竖图", landscape: "横图", square: "方图"};

function pressedOptions(values, selected, label, onChange) {
    const host = element("div", "", {class: "vistara-option-group", role: "group", "aria-label": label});
    for (const [key, text] of Object.entries(values)) {
        const option = button(text, () => onChange(key));
        option.dataset.option = key;
        host.append(option);
    }
    function paint(value) {
        for (const option of host.children) option.setAttribute("aria-pressed", String(option.dataset.option === String(value)));
    }
    paint(selected);
    return {host, paint};
}

function tagIndex(layout, panel, state, go) {
    const browser = element("section", "", {class: "pvi-tag-panel vistara-tag-index", "aria-label": "发布标签侧栏"});
    const search = element("input", "", {type: "search", placeholder: "查找发布标签", "aria-label": "查找发布标签", maxlength: "128"});
    const memory = "pvi-tag-sidebar-search";
    search.value = sessionStorage.getItem(memory) || "";
    let category = sessionStorage.getItem("pvi-tag-sidebar-category") || "";
    if (!Object.prototype.hasOwnProperty.call(categories, category)) category = "";
    const categoryButtons = pressedOptions(Object.assign({"": "全部类别"}, categories), category, "标签类别", value => {
        category = value;
        sessionStorage.setItem("pvi-tag-sidebar-category", value);
        categoryButtons.paint(value);
        load();
    });
    const presence = pressedOptions({"": "全部", has_tags: "有标签", no_tags: "无标签"}, state.presence || "",
        "标签状态", value => go({presence: value}));
    const status = element("p", "", {role: "status", class: "vistara-tag-index-status"});
    const list = element("ul", "", {class: "pvi-tag-rows"});
    const scroll = element("div", "", {class: "vistara-tag-index-scroll"});
    const sentinel = element("div", "", {class: "vistara-scroll-sentinel", "aria-hidden": "true", hidden: ""});
    const retry = button("重试加载标签", () => load(cursor));
    retry.hidden = true;
    scroll.append(list, sentinel, retry);
    browser.append(search, presence.host, categoryButtons.host, status, scroll);
    panel.append(browser);

    let cursor, serial = 0, timer, composing = false, query = search.value.trim();
    const watch = watchContinuation(sentinel, () => { if (cursor) load(cursor); }, scroll);
    const applied = termsOf(state);
    function action(row, group) {
        const same = term => term.field === row.field && term.value === row.value;
        const chosen = applied.some(term => same(term) && term.group === group);
        const next = applied.filter(term => !same(term));
        if (!chosen) {
            if (next.length >= 12) {
                status.textContent = "最多添加 12 项筛选。";
                return;
            }
            next.push({field: row.field, value: row.value, group});
        }
        go(replaceTerms(state, next));
    }
    function paint(row) {
        const selected = applied.find(term => term.field === row.field && term.value === row.value);
        const name = row.name || row.raw_tag;
        const li = element("li", "", {"data-raw-tag": row.raw_tag, "data-category": row.category});
        const tag = button("", () => action(row, "include"), "搜索 " + row.raw_tag);
        tag.setAttribute("aria-pressed", String(Boolean(selected && selected.group !== "exclude")));
        tag.title = [row.raw_tag, categories[row.category], ...row.aliases].filter(Boolean).join(" · ");
        const text = element("span", name);
        if (name !== row.raw_tag) text.append(element("small", row.raw_tag));
        tag.append(text, element("small", row.count.toLocaleString("zh-CN"), {class: "vistara-tag-count"}));
        const exclude = button("−", () => action(row, "exclude"), "排除 " + row.raw_tag);
        exclude.setAttribute("aria-pressed", String(Boolean(selected && selected.group === "exclude")));
        li.append(tag, exclude);
        require("./pvi_tag_home.js").candidateMenu(li, row.raw_tag);
        list.append(li);
    }
    async function load(start) {
        const request = ++serial;
        watch(false);
        retry.hidden = true;
        if (!start) {
            cursor = null;
            query = search.value.trim();
            list.replaceChildren();
            scroll.scrollTop = 0;
        }
        status.textContent = "正在读取标签…";
        try {
            const reply = await get("pvi/tag-index", {
                source: state.source || "any", q: query,
                category: category || undefined, cursor: start,
            });
            if (request !== serial || !browser.isConnected) return;
            reply.items.forEach(paint);
            cursor = reply.next_cursor;
            status.textContent = list.childElementCount
                ? (reply.total_count || list.childElementCount).toLocaleString("zh-CN") + " 个发布标签"
                : "没有匹配的发布标签";
            watch(Boolean(cursor) && query === search.value.trim() && !composing);
        } catch (error) {
            if (request !== serial || !browser.isConnected) return;
            if (start && error.response && ["CURSOR_STALE", "QUERY_CONTEXT_CHANGED"].includes(error.response.code)) {
                load();
                return;
            }
            status.textContent = error.message;
            retry.hidden = false;
        }
    }
    function schedule() {
        clearTimeout(timer);
        watch(false);
        if (composing) return;
        sessionStorage.setItem(memory, search.value);
        timer = setTimeout(() => { if (browser.isConnected) load(); }, 220);
    }
    search.addEventListener("input", schedule);
    search.addEventListener("compositionstart", () => { composing = true; clearTimeout(timer); watch(false); });
    search.addEventListener("compositionend", () => { composing = false; schedule(); });
    layout.addEventListener("pvi-words-changed", () => load());
    load();
}

function attributes(layout, state, go, searchForm, chips) {
    const drawer = element("aside", "", {id: "vistara-tag-drawer", class: "vistara-tag-drawer", "aria-label": "属性与人物筛选"});
    const control = button("筛选", () => display(drawer.hidden));
    control.prepend(icon("filter"));
    control.className = "vistara-drawer-toggle";
    control.setAttribute("aria-controls", drawer.id);
    const count = element("span", "", {class: "vistara-tag-count", "aria-hidden": "true"});
    control.append(count);
    const close = button("×", () => display(false, true), "收起筛选面板");
    const header = element("header", "", {class: "vistara-drawer-heading"});
    header.append(element("h2", "属性与人物筛选"), close);
    const form = element("form", "", {class: "vistara-drawer-form"});
    const body = element("div", "", {class: "vistara-drawer-body"});
    const feedback = element("p", "", {role: "alert"});
    const footer = element("footer", "", {class: "vistara-drawer-footer"});
    const narrow = matchMedia("(max-width: 1000px)").matches;
    const drawerMemory = "pvi-tag-drawer-open";
    let mode = state.file_format || "";
    let direction = termsOf(state).find(term => term.field === "orientation" && term.group === "include");
    direction = direction ? direction.value : "";
    let group = state.people_group || "", groupVersion = state.people_version || null;
    const appliedMode = (groupVersion || "").split("@")[1] || "standard";
    const peopleModeKey = "pvi-tag-people-mode";
    let peopleMode = group ? appliedMode : sessionStorage.getItem(peopleModeKey) || "standard";
    if (!/^(standard|step-\d+)$/.test(peopleMode)) peopleMode = "standard";
    const width = element("input", "", {type: "number", min: "0", step: "1", "aria-label": "最小宽度", placeholder: "自定义宽度"});
    width.value = state.min_width || "";
    const size = element("input", "", {type: "number", min: "0", step: "any", "aria-label": "最小文件大小", placeholder: "输入最小体积"});
    const units = {MB: 1024 ** 2, KB: 1024};
    let unit = state.min_bytes && state.min_bytes < units.MB ? "KB" : "MB";
    let bytes = state.min_bytes || 0;
    size.value = bytes ? bytes / units[unit] : "";

    function card(label, ...controls) {
        const section = element("section", "", {class: "vistara-filter-card"});
        section.append(element("h3", label), ...controls);
        return section;
    }
    const formatOptions = pressedOptions(formats, mode, "文件格式", value => { mode = value; formatOptions.paint(mode); });
    const widthOptions = pressedOptions({"0": "不限", 1080: "≥1080", 1600: "≥1600", 2560: "≥2560"},
        width.value || "0", "宽度预设", value => { width.value = Number(value) || ""; widthOptions.paint(value); });
    const orientOptions = pressedOptions(orientations, direction, "画幅方向", value => { direction = value; orientOptions.paint(value); });
    width.addEventListener("input", () => widthOptions.paint(width.value || "0"));
    const sizeOptions = pressedOptions({"0": "不限", 1: "≥1 MB", 5: "≥5 MB"},
        bytes / units.MB, "文件大小预设", value => {
            bytes = Number(value) * units.MB;
            size.value = bytes ? bytes / units[unit] : "";
            sizeOptions.paint(value);
        });
    const unitOptions = pressedOptions({MB: "MB", KB: "KB"}, unit, "大小单位", value => {
        if (!size.validity.valid) return;
        unit = value;
        size.value = bytes ? bytes / units[unit] : "";
        unitOptions.paint(value);
    });
    size.addEventListener("input", () => {
        bytes = Math.round(Number(size.value) * units[unit]);
        sizeOptions.paint(bytes / units.MB);
    });

    const groupSearch = element("input", "", {type: "search", "aria-label": "查找人物组", placeholder: "查找人物组"});
    const people = element("div", "", {class: "vistara-filter-people"});
    const peopleStatus = element("small", "正在读取人物组…", {role: "status"});
    const allPeople = button("全部人物", () => selectGroup(""));
    allPeople.className = "vistara-filter-all";
    const grain = element("input", "", {type: "range", min: "0", step: "1", "aria-label": "聚类粒度", disabled: ""});
    const grainValue = element("span", "");
    const grainLabel = element("label", "聚类粒度", {class: "vistara-filter-grain"});
    grainLabel.append(grainValue, grain);
    const sentinel = element("div", "", {class: "vistara-scroll-sentinel", "aria-hidden": "true", hidden: ""});
    const applyButton = element("button", "应用筛选", {type: "submit"});
    let retryCursor = "";
    const retry = button("重试加载人物组", () => {
        if (!loading) loadGroups(peopleMode, retryCursor);
    });
    retry.hidden = true;
    let selectedVersion = groupVersion;
    let legacyGroups, nextCursor = null, pending, timer, loadedMode = null, loading = false;
    const watch = watchContinuation(sentinel, () => { if (nextCursor && !loading) loadGroups(peopleMode, nextCursor); }, body);

    function selectGroup(key) {
        if (key && (loading || !groupVersion)) return;
        group = key;
        if (!key) selectedVersion = null;
        paintSelection();
    }
    function paintSelection() {
        allPeople.setAttribute("aria-pressed", String(!group));
        applyButton.disabled = Boolean(group && !groupVersion);
        for (const item of people.children) {
            item.setAttribute("aria-pressed", String(item.dataset.group === group));
            item.disabled = loading;
        }
    }
    function setLoading(value) {
        loading = value;
        people.setAttribute("aria-busy", String(value));
        paintSelection();
        if (value) {
            watch(false);
            retry.hidden = true;
            peopleStatus.textContent = "正在读取人物组…";
        }
    }
    async function loadGroups(requested, cursor = "") {
        clearTimeout(timer);
        if (pending) pending.abort();
        const request = new AbortController();
        pending = request;
        setLoading(true);
        if (!cursor) {
            if (requested !== loadedMode) {
                groupVersion = null;
                paintSelection();
            }
            nextCursor = null;
            people.replaceChildren();
        }
        try {
            const params = new URLSearchParams({mode: requested, q: groupSearch.value, cursor, selected: group});
            const legacyOffset = cursor.startsWith("legacy:") ? Number(cursor.slice(7)) : 0;
            const response = legacyOffset ? null : await fetch("/api/pvi/people-groups?" + params, {signal: request.signal});
            // A rebuilt frontend can be served by the previous local process until it safely restarts.
            const legacy = !response || response.status === 404;
            let reply = legacy ? legacyGroups : await response.json();
            if (response && legacy) {
                const previous = await fetch("/api/pvi/people?" + new URLSearchParams({mode: requested}),
                    {signal: request.signal});
                if (!previous.ok) throw new Error("人物组暂不可用。");
                reply = await previous.json();
                const query = groupSearch.value.trim().toLocaleLowerCase();
                reply.selected_present = !group || reply.groups.some(item => item.key === group);
                reply.groups = reply.groups.filter(item => (item.name || "候选组 " + item.key).toLocaleLowerCase().includes(query))
                    .map(({key, name, rep, items}) => ({key, name, rep, count: items.length}));
                legacyGroups = reply;
            }
            if (legacy) {
                const end = legacyOffset + 24;
                reply = Object.assign({}, reply, {groups: reply.groups.slice(legacyOffset, end),
                    next_cursor: end < reply.groups.length ? "legacy:" + end : null});
            }
            if (!drawer.isConnected || request.signal.aborted) return;
            if (!legacy && !response.ok) {
                if (cursor && reply.code === "PEOPLE_GROUP_CURSOR_STALE") {
                    groupVersion = null;
                    loadGroups(requested);
                    return;
                }
                if (requested !== "standard" && reply.code === "INVALID_STEP") {
                    peopleMode = "standard";
                    loadGroups(peopleMode);
                    return;
                }
                throw new Error(reply.description || "人物组暂不可用。");
            }
            loadedMode = requested;
            const version = requested === "standard" ? reply.version : reply.version + "@" + requested;
            const staleSelection = group && (!reply.selected_present || (selectedVersion && selectedVersion !== version));
            groupVersion = staleSelection ? null : version;
            grain.max = reply.steps;
            grain.value = reply.step;
            grain.disabled = !reply.steps || reply.indexed_page;
            grainLabel.hidden = reply.indexed_page;
            grainValue.textContent = grain.value + " / " + grain.max;
            sessionStorage.setItem(peopleModeKey, requested);
            for (const item of reply.groups) {
                const select = button(item.name || "候选组 " + item.key, () => {
                    groupVersion = version;
                    selectedVersion = version;
                    peopleStatus.textContent = "";
                    selectGroup(item.key);
                });
                select.dataset.group = item.key;
                if (item.rep) select.prepend(element("img", "", {src:"/api/pvi/portrait/" + item.rep, alt:"", loading:"lazy"}));
                select.append(element("span", String(item.count), {class:"vistara-tag-count"}));
                people.append(select);
            }
            nextCursor = reply.next_cursor;
            setLoading(false);
            peopleStatus.textContent = staleSelection ? "人物分组已变化，请重新选择或清除人物条件。"
                : people.childElementCount ? "" : "没有匹配的人物组";
            watch(Boolean(nextCursor));
        } catch (error) {
            if (!drawer.isConnected || request.signal.aborted) return;
            retryCursor = cursor;
            setLoading(false);
            peopleStatus.textContent = error.message;
            retry.hidden = false;
        }
    }
    function scheduleGroups() {
        if (pending) pending.abort();
        setLoading(true);
        clearTimeout(timer);
        timer = setTimeout(() => { if (drawer.isConnected) loadGroups(peopleMode); }, 160);
    }
    groupSearch.addEventListener("input", scheduleGroups);
    grain.addEventListener("input", () => {
        peopleMode = "step-" + grain.value;
        groupVersion = null;
        grainValue.textContent = grain.value + " / " + grain.max;
        scheduleGroups();
    });
    monitorNodeRemoval(drawer, () => {
        if (pending) pending.abort();
        clearTimeout(timer);
        watch(false);
    });
    const peopleSection = element("details", "", {class:"vistara-filter-card"});
    peopleSection.append(element("summary", "人物聚类"), groupSearch, allPeople, grainLabel, peopleStatus, people, sentinel, retry);
    peopleSection.open = Boolean(group);
    peopleSection.addEventListener("toggle", () => {
        if (peopleSection.open && loadedMode === null && !loading) loadGroups(peopleMode);
    });
    body.append(card("文件格式", formatOptions.host),
        card("分辨率与画幅", widthOptions.host, width, orientOptions.host),
        card("最小文件大小", unitOptions.host, sizeOptions.host, size),
        peopleSection);

    function display(open, focus = false) {
        drawer.hidden = !open;
        layout.classList.toggle("vistara-drawer-closed", !open);
        control.setAttribute("aria-expanded", String(open));
        if (!narrow) sessionStorage.setItem(drawerMemory, String(open));
        if (open && peopleSection.open && loadedMode === null && !loading) loadGroups(peopleMode);
        if (focus) control.focus();
    }
    function apply(reset) {
        if (!reset && group && !groupVersion) return;
        const terms = termsOf(state).filter(term => !(term.field === "orientation" && term.group === "include"));
        if (!reset && direction) {
            if (terms.length >= 12) {
                feedback.textContent = "最多添加 12 项筛选。";
                return;
            }
            terms.push({field: "orientation", value: direction, group: "include"});
        }
        if (!reset && (!Number.isSafeInteger(bytes) || bytes < 0)) {
            feedback.textContent = "文件大小超出了可用范围。";
            return;
        }
        go(Object.assign(replaceTerms(state, terms), {
            file_format: reset ? "" : mode,
            min_width: reset ? null : Number(width.value) || null,
            min_bytes: reset ? null : bytes || null,
            people_group: reset ? null : group || null,
            people_version: reset || !group ? null : groupVersion,
        }));
    }
    footer.append(button("重置条件", () => apply(true)), applyButton);
    form.append(body, feedback, footer);
    form.addEventListener("submit", event => { event.preventDefault(); apply(false); });
    drawer.addEventListener("keydown", event => {
        if (event.key === "Escape") { event.stopPropagation(); display(false, true); }
    });
    drawer.append(header, form);
    searchForm.append(control);
    layout.append(drawer);
    display(!narrow && sessionStorage.getItem(drawerMemory) !== "false");

    const labels = [
        [mode && formats[mode], "file_format", "", "文件格式"],
        [state.min_width && "宽 ≥ " + state.min_width + " px", "min_width", null, "最小宽度"],
        [bytes && "体积 ≥ " + (bytes / units[unit]).toLocaleString("zh-CN") + " " + unit, "min_bytes", null, "最小文件大小"],
        [group && "人物组", "people_group", null, "人物聚类"],
    ];
    const active = labels.filter(([label]) => label);
    count.textContent = active.length + Number(Boolean(direction)) || "";
    for (const [label, key, empty, title] of active) {
        const pill = element("span", label, {class: "pvi-chip"});
        pill.append(button("×", () => go(key === "people_group"
            ? {people_group: null, people_version: null} : {[key]: empty}), "移除" + title));
        chips.append(pill);
    }
}

module.exports = {tagIndex, attributes, pressedOptions};
