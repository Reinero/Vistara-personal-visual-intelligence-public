"use strict";

const uri = require("./util/uri.js");
const router = require("./router.js");
const topNavigation = require("./models/top_navigation.js");
const settings = require("./models/settings.js");
const {element, button, select, get, sidebar, homeUrl} = require("./pvi_browse.js");
const {installHomeSearch} = require("./pvi_home_search.js");

const sections = {
    folders: ["文件夹", "folder-open-o"], tags: ["标签", "tag"],
    mine: ["我的", "star-o"], people: ["人物", "users"],
};
const views = {favorites: "我的收藏", rated: "已评分图片", history: "评分历史"};

function returnFromDetail(parameters, assetId) {
    if (!parameters.home) return false;
    const state = JSON.parse(parameters.home);
    const saved = JSON.parse(sessionStorage.getItem("pvi-library-return:" + parameters.home) || "{}");
    router.show(homeUrl(state), {
        scrollX: 0, scrollY: saved.y || 0, selectedAsset: assetId, selectedEntry: saved.entry,
    });
    return true;
}

function dateAt(value) {
    const parts = value.split("-").map(Number);
    return new Date(parts[0], (parts[1] || 1) - 1, parts[2] || 1);
}

function day(value) {
    if (!value) return "";
    const date = new Date(value);
    return [date.getFullYear(), date.getMonth() + 1, date.getDate()].map(x => String(x).padStart(2, "0")).join("-");
}

function dayBefore(value) {
    if (!value) return "";
    const date = new Date(value);
    date.setDate(date.getDate() - 1);
    return day(date);
}

function time(value) {
    return value ? new Date(value).toLocaleString("zh-CN", {hour12: false}) : "时间未知";
}

function stars(value) {
    return value ? "★".repeat(value) : "未评分";
}

function dateControls(host, start, end, onApply) {
    const form = element("form", "", {class: "pvi-lib-form"});
    const period = select("日期精度", {year: "年", month: "月", day: "日", range: "日期区间"}, "range");
    const from = element("input", "", {type: "date", required: "", "aria-label": "开始日期"});
    const to = element("input", "", {type: "date", required: "", "aria-label": "结束日期"});
    const status = element("small", "", {role: "alert"});
    from.value = day(start);
    to.value = dayBefore(end);
    period.input.addEventListener("change", () => {
        from.type = {year: "number", month: "month", day: "date", range: "date"}[period.input.value];
        from.min = period.input.value === "year" ? "1678" : "";
        from.max = period.input.value === "year" ? "2261" : "";
        from.value = "";
        to.hidden = period.input.value !== "range";
        to.required = !to.hidden;
    });
    form.append(period.wrapper, from, to, element("button", "应用日期", {type: "submit"}), status);
    form.addEventListener("submit", event => {
        event.preventDefault();
        const first = dateAt(from.value);
        const mode = period.input.value;
        const last = mode === "range" ? dateAt(to.value) : new Date(first);
        if (last < first) {
            status.textContent = "结束日期须不早于开始日期。";
            return;
        }
        if (mode === "year") last.setFullYear(last.getFullYear() + 1);
        else if (mode === "month") last.setMonth(last.getMonth() + 1);
        else last.setDate(last.getDate() + 1);
        onApply(first.toISOString(), last.toISOString());
    });
    host.append(form);
}

function folderPanel(host, state, go) {
    const error = element("p", "", {role: "status"});
    const form = element("form", "", {class: "pvi-lib-form"});
    const path = element("input", "", {placeholder: "例如 game/portraits", "aria-label": "相对路径"});
    const tree = element("div", "", {class: "pvi-folder-tree", "aria-label": "登记图库目录树"});
    path.value = state.directory || "";
    const search = element("form", "", {class: "pvi-lib-form"});
    const query = element("input", "", {placeholder: "搜索目录名", "aria-label": "搜索目录名"});
    const recursive = element("input", "", {type: "checkbox", "aria-label": "包含子目录"});
    recursive.checked = state.recursive !== false;
    const recurseLabel = element("label", "包含子目录", {class: "pvi-lib-check"});
    recurseLabel.prepend(recursive);
    recursive.addEventListener("change", () => go({recursive: recursive.checked}));
    search.append(query, element("button", "查找", {type: "submit"}));
    const roots = [];
    let serial = 0;

    function openFolder(library, directory) {
        go({library, directory});
    }

    async function populate(list, lib, directory, version, needle = "", cursor = "") {
        const reply = await get("pvi/directories", {library: lib.id, directory, q: needle, cursor});
        if (version !== serial || !host.isConnected) return;
        for (const row of reply.items) {
            if (needle) {
                list.append(button(row.relative_path, () => openFolder(lib.id, row.relative_path)));
            } else {
                appendFolder(list, lib, row.relative_path, row.name, version);
            }
        }
        if (reply.next_cursor) {
            const more = button("更多目录", () => {
                more.remove();
                populate(list, lib, directory, version, needle, reply.next_cursor).catch(show);
            });
            list.append(more);
        }
    }
    const show = e => { error.textContent = e.message; };

    function appendFolder(list, lib, directory, name, version) {
        const node = element("div", "", {class: "pvi-folder-node"});
        const row = element("div", "", {class: "pvi-folder-row"});
        const children = element("div", "", {class: "pvi-folder-children", hidden: ""});
        const label = button(name, () => openFolder(lib.id, directory));
        label.setAttribute("aria-pressed", String(state.library === lib.id && state.directory === directory));
        const toggle = button("›", expand, "展开目录 " + name);
        toggle.setAttribute("aria-expanded", "false");
        let loaded = false;
        function expand() {
            children.hidden = !children.hidden;
            toggle.textContent = children.hidden ? "›" : "⌄";
            toggle.setAttribute("aria-expanded", String(!children.hidden));
            toggle.setAttribute("aria-label", (children.hidden ? "展开目录 " : "收起目录 ") + name);
            if (!children.hidden && !loaded) {
                loaded = true;
                populate(children, lib, directory, version).catch(e => {loaded = false; show(e);});
            }
        }
        row.append(toggle, label);
        node.append(row, children);
        list.append(node);
        if (state.library === lib.id && (!directory || (state.directory || "").startsWith(directory + "/"))) expand();
    }

    function drawTree() {
        const version = ++serial;
        tree.replaceChildren();
        for (const lib of roots) appendFolder(tree, lib, "", lib.name, version);
    }
    search.addEventListener("submit", event => {
        event.preventDefault();
        const needle = query.value.trim();
        if (!needle) return drawTree();
        const version = ++serial;
        tree.replaceChildren();
        for (const lib of roots) {
            const list = element("div", "", {class: "pvi-folder-search"});
            list.append(element("strong", lib.name));
            tree.append(list);
            populate(list, lib, "", version, needle).catch(show);
        }
    });
    host.append(search, tree, recurseLabel, form, error);
    get("pvi/libraries", {}).then(reply => {
        if (!host.isConnected) return;
        roots.push(...reply.items);
        if (!roots.length) return;
        const library = select("路径所属图库", Object.fromEntries(roots.map(item => [item.id, item.name])), state.library);
        form.append(library.wrapper, path, element("button", "打开路径", {type: "submit"}));
        form.addEventListener("submit", event => {event.preventDefault(); openFolder(library.input.value, path.value.trim());});
        drawTree();
    }).catch(show);
}

function minePanel(host, state, go) {
    const viewsList = element("div", "", {class: "pvi-mine-views"});
    for (const [view, title] of Object.entries(views)) {
        const control = button(title, () => go({view, sort: "recent", rating: null, history_start: null, history_before: null}));
        control.setAttribute("aria-pressed", String(view === (state.view || "favorites")));
        viewsList.append(control);
    }
    host.append(viewsList);
    if (state.view === "rated" || state.view === "history") {
        const rating = select("星级筛选", {all: "全部星级", one: "1 星", two: "2 星", three: "3 星", four: "4 星", five: "5 星"},
            ["all", "one", "two", "three", "four", "five"][state.rating || 0]);
        rating.input.addEventListener("change", () => go({rating: rating.input.selectedIndex || null}));
        host.append(rating.wrapper);
    }
    if (state.view === "rated") {
        const sort = select("评分排序", {recent: "最近评分", highest: "最高分", lowest: "最低分"}, state.sort);
        sort.input.addEventListener("change", () => go({sort: sort.input.value}));
        host.append(sort.wrapper);
    }
    if (state.view === "history") {
        host.append(element("p", "按操作时间倒序，星级可匹配变更前或变更后。"));
        dateControls(host, state.history_start, state.history_before, (start, before) => go({history_start: start, history_before: before}));
        if (state.history_start) host.append(button("清除历史日期", () => go({history_start: null, history_before: null})));
    }
}

function render(ctx) {
    let state;
    try {
        const serialized = new URLSearchParams(ctx.path.split("?")[1]).get("state");
        state = Object.assign({tab: "folders", source: "any", recursive: true, offset: 0}, JSON.parse(serialized || "{}"));
    } catch (_) {
        state = {tab: "folders", source: "any"};
    }
    if (state.tab === "dates") Object.assign(state, {tab: "folders", start: null, before: null, unknown: false});
    if (!(state.tab in sections)) state.tab = "folders";
    let browseView = null;
    const go = change => router.show(homeUrl(Object.assign({}, state, {
        offset: 0, browse_version: browseView && browseView.updating ? browseView.version : null,
    }, change)));
    topNavigation.activate("home");
    topNavigation.setTitle("本地图库");
    const layout = element("main", "", {class: "pvi-library"});
    const rail = element("nav", "", {class: "pvi-library-rail", "aria-label": "图库入口"});
    const panel = element("aside", "", {class: "pvi-library-panel", "aria-label": sections[state.tab][0] + "面板"});
    const content = element("section", "", {class: "pvi-library-content", "aria-label": "图库结果"});
    const heading = element("h1", state.tab === "mine" ? views[state.view || "favorites"] : "图库");
    const header = element("header", "", {class: "pvi-library-header"});
    const headingRow = element("div", "", {class: "pvi-library-heading-row"});
    const theme = button("", () => {
        try {
            settings.save({darkTheme: !settings.get().darkTheme});
        } finally {
            paintTheme();
        }
    });
    theme.className = "pvi-theme";
    function paintTheme() {
        const dark = settings.get().darkTheme === true;
        document.body.classList.toggle("darktheme", dark);
        theme.replaceChildren(element("i", "", {class: dark ? "fa fa-moon-o" : "fa fa-sun-o", "aria-hidden": "true"}));
        theme.append(dark ? " 深色" : " 浅色");
        theme.setAttribute("aria-label", dark ? "切换到浅色主题" : "切换到深色主题");
        theme.title = theme.getAttribute("aria-label");
    }
    paintTheme();
    headingRow.append(heading, theme);
    const resultBar = element("div", "", {class: "pvi-library-result-bar"});
    const status = element("p", "正在读取…", {role: "status", class: "pvi-library-status"});
    const current = element("div", "", {class: "pvi-library-scope"});
    const location = element("span", "位置：全部启用图库");
    const results = element("div", "", {class: "pvi-library-grid"});
    if (state.tab === "mine" && state.view === "history") results.classList.add("pvi-history-grid");
    const pager = element("nav", "", {class: "pvi-library-pager", "aria-label": "图库分页"});
    const form = element("form", "", {class: "pvi-lib-search"});
    const draft = element("input", "", {type: "text"});
    form.append(draft, element("button", "搜索", {type: "submit"}));
    for (const [tab, value] of Object.entries(sections)) {
        const item = button(value[0], () => go({tab}));
        item.setAttribute("aria-current", tab === state.tab ? "page" : "false");
        item.prepend(element("i", "", {class: "fa fa-" + value[1], "aria-hidden": "true"}));
        rail.append(item);
    }
    if (state.tab === "people") {
        topNavigation.setTitle("人物");
        require("./pvi_people.js").render(layout, rail, panel, theme);
        return;
    }
    if(state.tab!=="tags")panel.append(element("h2", sections[state.tab][0]));
    header.append(headingRow, current);
    resultBar.append(status, pager);
    if (state.tab !== "mine") {
        const order = select("图片排序", {
            name:"名称", path:"路径", created:"文件创建日期", modified:"修改日期",
            bytes:"文件体积", format:"格式", rating:"评分", area:"图像尺寸（像素面积）",
            orientation:"画面方向（横／方／竖）", imported:"导入日期", tags:"标签",
        }, (state.order || "imported_desc").split("_")[0]);
        const direction = select("方向", {asc:"升序",desc:"降序"}, (state.order || "imported_desc").split("_")[1]);
        direction.input.disabled = order.input.value === "tags";
        const sort = () => go({order:order.input.value === "tags" ? "tags" : order.input.value+"_"+direction.input.value});
        order.input.onchange = direction.input.onchange = sort;
        resultBar.insertBefore(order.wrapper, pager);
        resultBar.insertBefore(direction.wrapper, pager);
    }
    content.append(header, resultBar, results);
    layout.append(rail, panel, content);
    document.getElementById("content-holder").replaceChildren(layout);
    if (state.tab !== "mine") {
        current.append(location);
        if (state.library) current.append(button("移除目录范围", () => go({library: null, directory: null})));
        if (state.start || state.unknown) {
            current.append(element("span", state.unknown ? "导入日期未知" : "导入日期 " + day(state.start) + " 至 " + dayBefore(state.before)));
            current.append(button("移除日期范围", () => go({start: null, before: null, unknown: false})));
        }
        const search = element("div", "", {class: "pvi-library-search"});
        search.append(form);
        header.after(search);
        installHomeSearch(search, form, draft, state, go, () => browseView && browseView.version);
    }
    if (state.tab === "folders") folderPanel(panel, state, go);
    if (state.tab === "tags") {
        sidebar(panel, Object.assign({}, state, {home: JSON.stringify(state)}));
        require("./pvi_tag_home.js").attach(layout,panel,state,go);
    }
    if (state.tab === "mine") minePanel(panel, state, go);

    let resultsRevision = 0;
    let viewTimer;
    function refreshStaleView() {
        results.replaceChildren();
        pager.replaceChildren();
        status.textContent = "图库已更新，正在读取第一页…";
        browseView = null;
        if (state.offset || state.browse_version) go({browse_version: null});
        else refreshResults();
    }

    function refreshResults() {
        clearTimeout(viewTimer);
        const revision = ++resultsRevision;
        const current = () => layout.isConnected && revision === resultsRevision;
        const params = {state: JSON.stringify(state)};
        // Only this snapshotless Home read may be replayed. Posts navigation and
        // writes still use their original snapshot/revision checks.
        const retryDelays = [250, 500, 1000, 2000, 4000, 5000, 5000, 5000, 5000, 5000, 5000];
        const deadline = performance.now() + 40000;
        async function load() {
            for (const delay of [...retryDelays, null]) {
                try {
                    return await get("pvi/library-items", params);
                } catch (error) {
                    if (!current()) return;
                    if (!error.response || error.response.code !== "QUERY_CONTEXT_CHANGED"
                            || delay === null || performance.now() + delay >= deadline) throw error;
                    status.textContent = "图库正在更新，将自动重试…";
                    await new Promise(resolve => setTimeout(resolve, delay));
                    if (!current()) return;
                }
            }
        }
        load().then(reply => {
        if (!reply || !current()) return;
        results.replaceChildren();
        pager.replaceChildren();
        state.offset = reply.offset;
        browseView = reply.home_view;
        if (reply.library_name) {
            location.textContent = "位置：" + reply.library_name + (state.directory ? " / " + state.directory : "")
                + (state.recursive ? " · 包含子目录" : " · 仅当前目录");
        }
        status.textContent = (state.tab === "mine" ? views[state.view || "favorites"] + " · " : "")
            + reply.total_count + (state.tab === "mine" && state.view === "history" ? " 条记录" : " 张匹配")
            + (browseView && browseView.updating ? " · 图库正在更新" : "");
        const page = offset => go({offset, browse_version: browseView && browseView.version});
        const previous = button("上一页", () => page(reply.offset - reply.limit));
        const next = button("下一页", () => page(reply.offset + reply.limit));
        previous.disabled = reply.offset === 0;
        next.disabled = reply.offset + reply.limit >= reply.total_count;
        pager.append(previous, element("span", "第 " + (reply.offset / reply.limit + 1) + " 页"), next);
        const home = JSON.stringify(state);
        let selected;
        for (const item of reply.items) {
            const link = element("a", "", {class: "pvi-library-tile", "data-asset-id": item.id,
                "data-home": home,
                href: uri.formatClientLink("post", item.id, {home, source: state.source})});
            const img = element("img", "", {src: item.thumbnailUrl, alt: "", loading: "lazy"});
            const title = element("span", item.displayName, {title: item.displayName});
            link.append(img, title);
            if (state.tab === "mine") {
                const text = state.view === "history" ? stars(item.previous_rating) + " → " + stars(item.rating) + " · " + time(item.at)
                    : state.view === "rated" ? stars(item.rating) + " · " + time(item.rated_at)
                    : "收藏于 " + time(item.favorite_at);
                link.append(element("small", text));
            }
            if (item.event_id) link.dataset.eventId = item.event_id;
            link.addEventListener("click", () => {
                sessionStorage.setItem("pvi-library-return:" + home, JSON.stringify({y: window.scrollY, entry: item.event_id}));
            });
            if (ctx.state.selectedAsset === item.id && (!ctx.state.selectedEntry || item.event_id === ctx.state.selectedEntry)) {
                selected = link;
                link.dataset.current = "true";
                link.setAttribute("aria-current", "true");
            }
            results.append(link);
        }
        requestAnimationFrame(() => {
            if (!layout.isConnected) return;
            window.scrollTo(0, ctx.state.scrollY || 0);
            if (selected) selected.focus({preventScroll: true});
        });
        if (browseView) {
            const version = browseView.version;
            const check = async () => {
                if (!current()) return;
                try {
                    await get("pvi/home-view", {view: version});
                } catch (error) {
                    if (current() && error.response && error.response.code === "HOME_VIEW_STALE") {
                        refreshStaleView();
                        return;
                    }
                }
                if (current()) viewTimer = setTimeout(check, 2000);
            };
            viewTimer = setTimeout(check, 2000);
        }
    }).catch(error => {
        if (!current()) return;
        if (error.response && error.response.code === "HOME_VIEW_STALE" && state.browse_version) {
            refreshStaleView();
            return;
        }
        results.replaceChildren();pager.replaceChildren();status.textContent=error.message;
    });
    }
    layout.addEventListener("pvi-words-changed",refreshResults);
    refreshResults();
}

function register(appRouter) {
    appRouter.enter([], render);
}

module.exports = {register, returnFromDetail};
