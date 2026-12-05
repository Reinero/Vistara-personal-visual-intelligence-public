"use strict";

const uri = require("./util/uri.js");
const router = require("./router.js");
const topNavigation = require("./models/top_navigation.js");
const {monitorNodeRemoval} = require("./util/views.js");
const {element, button, select, get, homeUrl} = require("./pvi_browse.js");
const {installHomeSearch} = require("./pvi_home_search.js");

const {activate, sections, icon} = require("./vistara_shell.js");
const {call} = require("./pvi_workstation.js");

const {tagIndex, attributes} = require("./vistara_tag_workspace.js");
const mine = require("./vistara_mine.js");
const {galleryControls} = require("./vistara_gallery_controls.js");

const returnKey = "pvi-gallery-return-v2";
const legacyReturnPrefix = "pvi-library-return:";
const returnLimit = 24;
const returnOffsetLimit = 2000000;

function parseRecord(raw) {
    try {
        const value = JSON.parse(raw);
        return value && typeof value === "object" && !Array.isArray(value) ? value : null;
    } catch (_) {
        return null;
    }
}

function loadReturns() {
    try {
        const data = JSON.parse(sessionStorage.getItem(returnKey));
        return Array.isArray(data) ? data.slice(-returnLimit).filter(row => row && typeof row.home === "string") : [];
    } catch (_) {
        return [];
    }
}

function saveReturn(home, anchor, entry) {
    try {
        const records = loadReturns().filter(row => row.home !== home);
        records.push({home, anchor, entry});
        sessionStorage.setItem(returnKey, JSON.stringify(records.slice(-returnLimit)));
        for (let i = sessionStorage.length - 1; i >= 0; --i) {
            const key = sessionStorage.key(i);
            if (key && key.startsWith(legacyReturnPrefix)) sessionStorage.removeItem(key);
        }
    } catch (_) {
        // The history entry still contains the position when storage is unavailable.
    }
}

function returnFromDetail(parameters, assetId) {
    if (parameters.people) {
        try {
            const people = parseRecord(parameters.people);
            if (!people) return false;
            router.show(homeUrl({tab:"people", sort_keys:people.sort_keys, group_by:people.group_by,
                terms:people.terms,presence:people.presence,source:people.source,mode:people.match,
                folder_scopes:people.folder_scopes,folder_scope_empty:people.folder_scope_empty,recursive:people.recursive}), {peopleBrowse: people, selectedAsset: assetId});
            return true;
        } catch (_) {
            return false;
        }
    }
    if (!parameters.home) return false;
    const state = parseRecord(parameters.home);
    if (!state) return false;
    if (state.offset !== undefined && !validOffset(state.offset)) return false;
    let saved = loadReturns().find(row => row.home === parameters.home);
    if (!saved) {
        try { saved = parseRecord(sessionStorage.getItem(legacyReturnPrefix + parameters.home)); } catch (_) {}
    }
    const anchor = saved && saved.anchor;
    const valid = anchor && validOffset(anchor.offset) && Number.isFinite(anchor.top);
    router.show(homeUrl(state), {
        galleryAnchor: valid ? anchor : undefined, selectedAsset: assetId,
        selectedEntry: saved && typeof saved.entry === "string" ? saved.entry : undefined,
    });
    return true;
}

// Reattach the already decoded thumbnail only after a fresh, authorized
// page response includes the same visible asset. Hold at most one image.
let returnThumbnail;

function validOffset(offset) {
    return Number.isSafeInteger(offset) && offset >= 0 && offset <= returnOffsetLimit && offset % 42 === 0;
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

function folderScopes(state) {
    return state.folder_scopes&&state.folder_scopes.length ? state.folder_scopes :
        state.library ? [{library: state.library, directory: state.directory || ""}] : [];
}

function folderScopeChange(folder_scopes, folder_scope_empty = false) {
    return {library: null, directory: null, folder_scopes, folder_scope_empty};
}

function mountFolderScope(host, state, go, status) {
    const scopes = folderScopes(state);
    const apply = (paths, empty) => go(folderScopeChange(paths, empty));
    const picker = require("./pvi_album_scope.js").albumScope(null, element("p","",{role:"status"}), true, {
        paths: scopes, empty: state.folder_scope_empty, apply,
    });
    host.append(icon("folder-o"), picker.host);
    picker.load().catch(error => { status.textContent = error.message; });
    if (scopes.length || state.folder_scope_empty)
        host.append(button("×", () => apply([], false), "移除目录范围"));
}

function folderPanel(host, state, go, reveal) {
    const error = element("p", "", {role: "status"});
    const form = element("form", "", {class: "pvi-lib-form"});
    const path = element("input", "", {placeholder: "例如 game/portraits", "aria-label": "相对路径"});
    const tree = element("div", "", {class: "pvi-folder-tree", "aria-label": "登记图库目录树"});
    const scopes = folderScopes(state);
    const includes = scopes.filter(scope => !scope.exclude);
    const single = includes.length === 1 ? includes[0] : null;
    path.value = single ? single.directory : "";
    const search = element("form", "", {class: "pvi-lib-form"});
    const query = element("input", "", {placeholder: "搜索目录名", "aria-label": "搜索目录名"});
    const recursive = element("input", "", {type: "checkbox", "aria-label": "包含子目录"});
    recursive.checked = state.recursive !== false;
    const recurseLabel = element("label", "包含子目录", {class: "pvi-lib-check"});
    recurseLabel.prepend(recursive);
    recursive.addEventListener("change", () => go({recursive: recursive.checked}));
    const find = element("button", "", {type: "submit", "aria-label": "查找目录", title: "查找目录"});
    find.append(icon("search"));
    search.classList.add("vistara-folder-search");
    search.append(query, find);
    const roots = [];
    let serial = 0;

    function openFolder(library, directory) {
        const selected = includes.some(scope => scope.library === library && scope.directory === directory);
        const next = scopes.filter(scope => {
            if (scope.library !== library) return true;
            if (scope.exclude) return scope.directory !== directory;
            if (selected) return scope.directory !== directory;
            const child = directory && (!scope.directory || directory.startsWith(scope.directory + "/"));
            return !child;
        });
        if (!selected) next.push({library, directory});
        if (next.length > 50) { show(new Error("最多选择 50 个目录。")); return; }
        go(folderScopeChange(next));
    }
    function labelFolder(lib, directory, label) {
        const control = button(label, () => openFolder(lib.id, directory));
        control.setAttribute("aria-pressed", String(includes.some(scope =>
            scope.library === lib.id && scope.directory === directory)));
        if (!directory) for (const type of ["contextmenu", "keydown"]) {
            control.addEventListener(type, event => openRename(event, control, lib));
        }
        return control;
    }

    async function populate(list, lib, directory, version, needle = "", cursor = "") {
        const reply = await get("pvi/directories", {library: lib.id, directory, q: needle, cursor});
        if (version !== serial || !host.isConnected) return;
        for (const row of reply.items) {
            if (needle) {
                list.append(labelFolder(lib, row.relative_path, row.relative_path));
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
    const menu = element("div", "", {class: "people-context folder-context", popover: "auto",
        "aria-label": "合集操作"});
    const dialog = element("dialog", "", {class: "pvi-tag-dialog", "aria-label": "重命名合集"});
    function openRename(event, control, lib) {
        if (event.type === "keydown" && event.key !== "ContextMenu" && !(event.shiftKey && event.key === "F10")) return;
        event.preventDefault();
        if (menu.matches(":popover-open")) menu.hidePopover();
        menu.replaceChildren(button("重命名合集", () => {
            menu.hidePopover();
            renameCollection(lib);
        }));
        menu.showPopover();
        const box = control.getBoundingClientRect();
        menu.style.left = Math.max(4, Math.min(event.type === "keydown" ? box.left : event.clientX,
            innerWidth - menu.offsetWidth - 4)) + "px";
        menu.style.top = Math.max(4, Math.min(event.type === "keydown" ? box.bottom : event.clientY,
            innerHeight - menu.offsetHeight - 4)) + "px";
        menu.firstElementChild.focus();
    }

    function renameCollection(lib) {
        const form = element("form", "", {class: "pvi-lib-form"});
        const name = element("input", "", {type: "text", required: "", maxlength: "255", "aria-label": "合集显示名"});
        const feedback = element("p", "", {role: "alert"});
        const submit = element("button", "确认重命名", {type: "submit"});
        const cancel = button("取消", () => dialog.close());
        let inFlight = false, attemptedName, operation;
        name.value = lib.name;
        dialog.oncancel = event => { if (inFlight) event.preventDefault(); };
        form.onsubmit = async event => {
            event.preventDefault();
            if (inFlight) return;
            if (attemptedName !== name.value) {
                attemptedName = name.value;
                operation = crypto.randomUUID();
            }
            inFlight = submit.disabled = cancel.disabled = name.disabled = true;
            feedback.textContent = "";
            try {
                await call("collection_rename", lib.id, {
                    display_name: attemptedName, expected_name: lib.name,
                }, {}, operation);
                dialog.close();
                go({}, {folderReveal: {library: lib.id, directory: ""}});
            } catch (failure) {
                feedback.textContent = failure.message;
                inFlight = submit.disabled = cancel.disabled = name.disabled = false;
                name.focus();
            }
        };
        form.append(name, submit, cancel, feedback);
        dialog.replaceChildren(element("h2", "重命名合集"), form);
        dialog.showModal();
        name.select();
    }

    function appendFolder(list, lib, directory, name, version) {
        const node = element("div", "", {class: "pvi-folder-node"});
        const row = element("div", "", {class: "pvi-folder-row"});
        const children = element("div", "", {class: "pvi-folder-children", hidden: ""});
        const label = labelFolder(lib, directory, name);
        label.prepend(icon("folder-o"));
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
        if ([...scopes, ...(reveal ? [reveal] : [])].some(scope => scope.library === lib.id &&
            (!directory || scope.directory === directory || scope.directory.startsWith(directory + "/")))) expand();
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
    const options = element("footer", "", {class: "vistara-folder-options"});
    const pathDetails = element("details");
    pathDetails.append(element("summary", "按相对路径浏览"), form);
    options.append(recurseLabel, pathDetails, error);
    host.append(search, tree, options, menu, dialog);
    get("pvi/libraries", {}).then(reply => {
        if (!host.isConnected) return;
        roots.push(...reply.items);
        if (!roots.length) return;
        const library = select("路径所属图库", Object.fromEntries(roots.map(item => [item.id, item.name])), single&&single.library);
        form.append(library.wrapper, path, element("button", "浏览", {type: "submit"}));
        const selected = roots.find(item => single && item.id === single.library);
        if (selected) {
            const open = button("打开目录", async () => {
                open.disabled = true;
                try { await call("open_folder", selected.id, {directory: single.directory}); }
                catch (error) { show(error); }
                finally { open.disabled = false; }
            });
            open.prepend(icon("external-link"));
            options.insertBefore(open, pathDetails);
        }
        form.addEventListener("submit", event => {
            event.preventDefault();
            go(folderScopeChange([{library: library.input.value, directory: path.value.trim()}]));
        });
        drawTree();
    }).catch(show);
}

const pictureOrders = {
    name:"名称", path:"路径", created:"文件创建日期", modified:"修改日期",
    bytes:"文件体积", format:"格式", rating:"评分", area:"图像尺寸",
    orientation:"画面方向", imported:"导入日期", tags:"标签", people:"人物组",
};

const galleryPreferenceKey = "pvi-gallery-order-v1";

function restoreGalleryOrder(state) {
    try {
        const saved = JSON.parse(localStorage.getItem(galleryPreferenceKey) || "{}");
        if (!state.sort_keys && !state.order && Array.isArray(saved.sort_keys)) state.sort_keys = saved.sort_keys;
        if (!state.group_by && typeof saved.group_by === "string") state.group_by = saved.group_by;
    } catch (_) {}
}

function galleryOrdering(host, state, go, resume) {
    const keys = state.sort_keys || (state.order === "tags" ? ["tags_asc"]
        : state.order && state.order !== "imported_desc" ? [state.order] : []);
    const details = element("details", "", {class:"vistara-gallery-order"});
    const summary = element("summary", "图片排序", {"aria-label":"图片排序"});
    if (keys.length) summary.append(element("span", String(keys.length), {class:"vistara-order-count"}));
    const menu = element("div", "", {class:"vistara-order-menu", role:"group", "aria-label":"选择最多三个排序条件"});
    function apply(change, focus) {
        const next = Object.assign({sort_keys:keys, group_by:state.group_by || "none"}, change);
        try { localStorage.setItem(galleryPreferenceKey, JSON.stringify(next)); } catch (_) {}
        go(Object.assign({order:"imported_desc"}, next), focus);
    }
    const update = (field, type, next) => apply({sort_keys:next}, {galleryOrderFocus:{field, type}});
    const fieldOf = key => key.slice(0, key.lastIndexOf("_"));
    const chosen = keys.map(fieldOf).filter(field => Object.keys(pictureOrders).includes(field));
    const fields = [...chosen, ...Object.keys(pictureOrders).filter(field => !chosen.includes(field))];
    let drag = null;
    let suppressClick = false;

    function move(from, to) {
        if (from === to || to < 0 || to >= keys.length) return;
        const next = keys.slice();
        const [key] = next.splice(from, 1);
        next.splice(to, 0, key);
        update(fieldOf(key), "checkbox", next);
    }

    function dropRow(event) {
        const hit = document.elementFromPoint(event.clientX, event.clientY);
        const row = hit && hit.closest(".vistara-order-option[data-priority]");
        return row && menu.contains(row) ? row : null;
    }

    function stopDrag(event, commit) {
        if (!drag || drag.id !== event.pointerId) return;
        const {row, index, handle, active, target, id} = drag;
        const destination = active && commit ? dropRow(event) : null;
        drag = null;
        row.classList.remove("is-dragging");
        if (target) delete target.dataset.drop;
        if (handle.hasPointerCapture(id)) handle.releasePointerCapture(id);
        if (!active) return;
        suppressClick = true;
        setTimeout(() => { suppressClick = false; }, 0);
        if (destination) move(index, Number(destination.dataset.priority));
    }

    menu.addEventListener("click", event => {
        if (!suppressClick) return;
        event.preventDefault();
        event.stopPropagation();
    }, true);
    menu.addEventListener("pointermove", event => {
        if (!drag || drag.id !== event.pointerId) return;
        if (!drag.active) {
            if (Math.hypot(event.clientX - drag.x, event.clientY - drag.y) < 5) return;
            drag.active = true;
            drag.row.classList.add("is-dragging");
        }
        const target = dropRow(event);
        if (target === drag.target) return;
        if (drag.target) delete drag.target.dataset.drop;
        drag.target = target;
        if (target && target !== drag.row) {
            target.dataset.drop = Number(target.dataset.priority) < drag.index ? "before" : "after";
        }
    });
    menu.addEventListener("pointerup", event => stopDrag(event, true));
    menu.addEventListener("pointercancel", event => stopDrag(event, false));
    menu.addEventListener("lostpointercapture", event => stopDrag(event, false));

    for (const field of fields) {
        const label = pictureOrders[field];
        const index = keys.findIndex(key => key.startsWith(field + "_"));
        const checked = index >= 0;
        const row = element("div", "", {class:"vistara-order-option"});
        const checkbox = element("input", "", {type:"checkbox", "aria-label":"使用" + label + "排序"});
        checkbox.checked = checked;
        checkbox.disabled = !checked && keys.length === 3;
        checkbox.onchange = () => update(field, "checkbox", checked ? keys.filter((_, i) => i !== index) : [...keys, field+"_desc"]);
        const arrow = checked && keys[index].endsWith("_asc") ? "↑" : "↓";
        const hint=field==="people"?(arrow==="↑"?"未整理聚类组优先":"已保存人物组优先"):"";
        const option = button("", () => {
            if (!checked) update(field, "button", [...keys, field+"_desc"]);
            else update(field, "button", keys.map((key, i) => i === index
                ? field + (arrow === "↑" ? "_desc" : "_asc") : key));
        }, checked ? label + " " + arrow + (hint?"，"+hint:"") + "，点击反转方向" : label);
        if(hint)option.title=hint;
        option.disabled = checkbox.disabled;
        const rank = element("span", checked ? String(index + 1) : "",
            {class:"vistara-order-priority", "aria-hidden":"true"});
        const square = element("label", "", {class:"vistara-order-check"});
        if (checked) {
            row.dataset.priority = index;
            square.title = "优先级 " + (index + 1) + " · 拖动调整";
            checkbox.setAttribute("aria-keyshortcuts", "Alt+ArrowUp Alt+ArrowDown");
            checkbox.setAttribute("aria-description", "优先级 " + (index + 1) + "，可拖动或按 Alt 加上下方向键调整");
            checkbox.addEventListener("pointerdown", event => {
                if (!event.isPrimary || event.button !== 0) return;
                drag = {row, index, handle:checkbox, id:event.pointerId, x:event.clientX, y:event.clientY};
                checkbox.setPointerCapture(event.pointerId);
            });
            checkbox.addEventListener("keydown", event => {
                if (!event.altKey || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
                event.preventDefault();
                move(index, index + (event.key === "ArrowUp" ? -1 : 1));
            });
        }
        square.append(checkbox, rank);
        option.append(element("span", label));
        if (checked) option.append(element("span", arrow, {class:"vistara-order-arrow",
            "data-direction":arrow === "↑" ? "asc" : "desc", "aria-hidden":"true"}));
        row.append(square, option);
        menu.append(row);
        if (resume && resume.field === field) requestAnimationFrame(() => {
            const control = resume.type === "checkbox" ? checkbox : option;
            control.focus({preventScroll:true});
        });
    }
    details.open = Boolean(resume);
    details.addEventListener("keydown", event => {
        if (event.key === "Escape" && details.open) {
            if (drag) stopDrag({pointerId:drag.id}, false);
            details.open = false;
            summary.focus();
        }
    });
    const dismiss = event => { if (!details.contains(event.target)) details.open = false; };
    document.addEventListener("pointerdown", dismiss);
    monitorNodeRemoval(details, () => document.removeEventListener("pointerdown", dismiss));
    details.append(summary, menu);

    const groups = select("分组", {
        none:"无", path:"路径", format:"格式", people:"人脸",
        week:"文件日期 · 周", month:"文件日期 · 月", year:"文件日期 · 年",
    }, state.group_by || "none");
    groups.wrapper.classList.add("vistara-gallery-group-control");
    groups.input.onchange = () => apply({group_by:groups.input.value});
    host.append(details, groups.wrapper);
}

function groupHeading(item, grouping) {
    if (!item.groupLabel) {
        return {path:"路径未知", format:"格式未知", people:"无人物分组"}[grouping] || "文件日期未知";
    }
    if (grouping === "week") {
        const start = dateAt(item.groupLabel);
        const end = new Date(start.getFullYear(), start.getMonth(), start.getDate() + 6);
        return item.groupLabel + " 至 " + [end.getFullYear(), String(end.getMonth() + 1).padStart(2, "0"),
            String(end.getDate()).padStart(2, "0")].join("-");
    }
    return item.groupLabel;
}

function gallerySections(host, scope, grouping, onToggle = () => {}) {
    const foldKey = "pvi-gallery-folds:" + scope + ":" + grouping;
    let collapsed;
    try { collapsed = new Set(JSON.parse(sessionStorage.getItem(foldKey) || "[]")); }
    catch (_) { collapsed = new Set(); }
    const sections = new Map();

    function makeSection(item) {
        const key = item.groupKey;
        const label = groupHeading(item, grouping);
        const section = element("section", "", {class:"vistara-gallery-group"});
        if (grouping === "path" && item.groupKey) section.dataset.transferDirectory = item.groupKey;
        const heading = element("h2");
        const content = element("div", "", {class:"vistara-gallery-group-images"});
        const toggle = button("", () => {
            if (collapsed.has(key)) collapsed.delete(key);
            else collapsed.add(key);
            try { sessionStorage.setItem(foldKey, JSON.stringify([...collapsed].slice(-500))); } catch (_) {}
            const closing = collapsed.has(key);
            onToggle(content, closing);
            sync();
        }, label);
        toggle.append(icon("angle-down"), element("span", label, {title:label}));
        function sync() {
            const open = !collapsed.has(key);
            toggle.setAttribute("aria-expanded", String(open));
            content.hidden = !open;
        }
        heading.append(toggle);
        section.append(heading, content);
        sync();
        return {section, content, sync};
    }

    function add(items, prepend, focus, renderBatch) {
        if (!grouping) return renderBatch(host, items);
        const runs = [];
        for (const item of items) {
            const prior = runs[runs.length - 1];
            if (prior && prior[0].groupKey === item.groupKey) prior.push(item);
            else runs.push([item]);
        }
        if (prepend) runs.reverse();
        let chosen;
        for (const rows of runs) {
            const key = rows[0].groupKey;
            let group = sections.get(key);
            if (!group) {
                group = makeSection(rows[0]);
                sections.set(key, group);
                if (prepend) host.prepend(group.section);
                else host.append(group.section);
            }
            if (focus && rows.some(row => row.id === focus)) {
                collapsed.delete(key);
                group.sync();
            }
            chosen = renderBatch(group.content, rows) || chosen;
        }
        return chosen;
    }
    return {add, clear: () => sections.clear()};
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
    restoreGalleryOrder(state);
    if ((state.tab === "people" || state.tab === "mine") && !state.sort_keys
            && state.order && state.order !== "imported_desc") {
        state.sort_keys = [state.order === "tags" ? "tags_asc" : state.order];
    }
    let anchor = ctx.state.galleryAnchor;
    if (anchor) state.offset = anchor.offset;
    let browseView = null;
    const go = (change, routeState) => router.show(homeUrl(Object.assign({}, state, {
        offset: 0, browse_version: browseView && browseView.updating && !("folder_scopes" in change)
            ? browseView.version : null,
    }, change)), routeState);
    topNavigation.activate("home");
    topNavigation.setTitle(state.tab === "tags" ? "标签" : state.tab === "mine" ? "我的" : "本地图库");
    const layout = element("main", "", {class: "pvi-library"});
    const isTags = state.tab === "tags";
    const isMine = state.tab === "mine";
    const isHistory = isMine && state.view === "history";
    if (isTags) layout.classList.add("tag-workspace");
    if (isMine) layout.classList.add("mine-workspace");
    let updateMine;
    activate(state.tab, state);
    const panel = element("aside", "", {id: "vistara-sidebar", class: "pvi-library-panel",
        "aria-label": sections[state.tab][0] + "面板"});
    const content = element("section", "", {class: "pvi-library-content", "aria-label": "图库结果"});
    const header = element("header", "", {class: "vistara-gallery-toolbar"});
    const sidebarHeader = element("div", "", {class: "vistara-sidebar-header"});
    const collapse = button("", () => setCollapsed(true), "收起侧栏");
    const expand = button("", () => setCollapsed(false), "展开侧栏");
    collapse.append(icon("angle-left"));
    expand.append(icon("angle-right"));
    expand.className = "vistara-panel-toggle";
    for (const control of [expand, collapse]) control.setAttribute("aria-controls", panel.id);
    sidebarHeader.append(element("h2", isMine ? "我的空间" : sections[state.tab][0]), collapse);
    panel.append(sidebarHeader);
    const compact = matchMedia("(max-width: 800px)");
    function setCollapsed(collapsed, focus = true) {
        layout.classList.toggle("vistara-panel-collapsed", collapsed);
        panel.hidden = collapsed;
        expand.hidden = !collapsed;
        expand.setAttribute("aria-expanded", String(!collapsed));
        if (focus) (collapsed ? expand : collapse).focus();
    }
    setCollapsed(compact.matches, false);
    const collapseOnNarrow = event => { if (event.matches) setCollapsed(true, false); };
    compact.addEventListener("change", collapseOnNarrow);
    monitorNodeRemoval(layout, () => compact.removeEventListener("change", collapseOnNarrow));
    const resultBar = element("div", "", {class: "pvi-library-result-bar"});
    const status = element("p", "正在读取…", {role: "status", class: "pvi-library-status"});
    const current = element("div", "", {class: "pvi-library-scope"});
    const results = element("div", "", {class: "pvi-library-grid"});
    if (isHistory) results.classList.add("pvi-history-grid");

    const conditions = isTags ? element("div", "", {class: "vistara-tag-conditions", "aria-label": "当前生效条件"}) : null;
    const form = element("form", "", {class: "pvi-lib-search"});
    const draft = element("input", "", {type: "text"});
    form.append(draft, element("button", "搜索", {type: "submit"}));
    if (state.tab === "people") {
        topNavigation.setTitle("人物");
        if (typeof state.person === "string") {
            ctx.state.peopleBrowse = {view:"originals", group:state.person};
        }
        require("./pvi_people.js").render(layout, panel, expand, ctx, state);
        return;
    }
    header.append(resultBar);
    resultBar.append(status);
    galleryOrdering(resultBar, state, go, ctx.state.galleryOrderFocus);
    const {modes, sizeLabel} = galleryControls(results, {detail: isTags, onLayout: changeGalleryGeometry});
    if (!isHistory) resultBar.append(modes, sizeLabel);
    const more = button("继续加载图片", () => loadMore());
    more.hidden = true;
    const earlier = button("加载前面的图片", () => loadEarlier());
    earlier.hidden = true;
    content.append(header, earlier, results, more);
    layout.append(panel, content);
    document.getElementById("content-holder").replaceChildren(layout);
    mountFolderScope(current, state, go, status);
    if (state.tab !== "mine") {
        if (state.start || state.unknown) {
            current.append(element("span", state.unknown ? "导入日期未知" : "导入日期 " + day(state.start) + " 至 " + dayBefore(state.before)));
            current.append(button("移除日期范围", () => go({start: null, before: null, unknown: false})));
        }
        const search = element("div", "", {class: "pvi-library-search"});
        search.append(form);
        header.prepend(search);
        installHomeSearch(search, form, draft, state, go, () => browseView && browseView.version, resultBar, conditions);
        if (conditions) header.insertBefore(conditions, resultBar);
        form.prepend(expand, current);
    } else {
        resultBar.prepend(expand, current);
    }
    if (state.tab === "folders") folderPanel(panel, state, go, ctx.state.folderReveal);
    if (isTags) {
        tagIndex(layout, panel, state, go);
        attributes(layout, state, go, form, conditions);
        require("./pvi_tag_home.js").attach(layout, panel, state, go);
    }
    if (isMine) updateMine = mine.mount(panel, header, state, go, dateControls);

    require("./pvi_file_transfer.js").attach(content, () => folderScopes(state), status, () => state.folder_scope_empty);
    const grouping = state.group_by && state.group_by !== "none" ? state.group_by : null;
    const orderedHistory = isHistory && Boolean(grouping || (state.sort_keys || []).length);
    const grouped = gallerySections(results, state.tab, grouping, (content, closing) => {
        if (closing) for (const batch of content.children) retireBatch(batch);
        foldedPages = 0;
        queueMicrotask(armMore);
    });

    const batches = new Map();
    let mounted = new Set();
    let nearby = new WeakSet();
    let restoring = false;
    let foldedPages = 0;
    const pendingThumbnails=new Set();
    const loadingThumbnails=new Map();
    function pumpThumbnails(){
        if(!layout.isConnected||document.hidden)return;
        // Leave HTTP connections available for navigation while the grid fills.
        for(const img of pendingThumbnails){
            if(loadingThumbnails.size>=3)break;
            pendingThumbnails.delete(img);
            if(!img.isConnected||img.hasAttribute("src"))continue;
            const done=()=>{
                forgetThumbnail(img);
                pumpThumbnails();
            };
            loadingThumbnails.set(img,done);
            img.addEventListener("load",done);
            img.addEventListener("error",done);
            img.src=img.dataset.thumbnail;
        }
    }
    function forgetThumbnail(img){
        pendingThumbnails.delete(img);
        const done=loadingThumbnails.get(img);
        if(done){
            img.removeEventListener("load",done);
            img.removeEventListener("error",done);
            loadingThumbnails.delete(img);
        }
    }
    const viewportThumbnails = new IntersectionObserver(entries => {
        if(!layout.isConnected)return;
        for(const entry of entries){
            const img=entry.target;
            if(entry.isIntersecting && img.isConnected){
                if(!img.hasAttribute("src"))pendingThumbnails.add(img);
            }else{
                forgetThumbnail(img);
                if(!img.complete)img.removeAttribute("src");
            }
        }
        pumpThumbnails();
    }, {rootMargin:"320px 0px"});
    document.addEventListener("visibilitychange",pumpThumbnails);

    function releaseThumbnails(host) {
        for (const img of host.querySelectorAll("img[data-thumbnail]")) {
            forgetThumbnail(img);
            viewportThumbnails.unobserve(img);
            if(returnThumbnail && returnThumbnail.image===img)img.remove();
            else img.removeAttribute("src");
        }
    }
    monitorNodeRemoval(layout, () => {
        viewportThumbnails.disconnect();
        document.removeEventListener("visibilitychange",pumpThumbnails);
        releaseThumbnails(results);
    });
    function visibleTile() {
        for (const batch of mounted) {
            const edge = batch.getBoundingClientRect();
            if (edge.bottom <= 0 || edge.top >= window.innerHeight) continue;
            for (const tile of batch.querySelectorAll(".pvi-library-tile")) {
                const rect = tile.getBoundingClientRect();
                if (rect.bottom > 0 && rect.top < window.innerHeight) return tile;
            }
        }
        return null;
    }
    function retireBatch(batch) {
        if (!mounted.has(batch) || batch.contains(document.activeElement)) return;
        const height = batch.getBoundingClientRect().height;
        if (!height) return;
        batch.style.minHeight = height + "px";
        releaseThumbnails(batch);
        batch.replaceChildren();
        mounted.delete(batch);
    }
    function changeGalleryGeometry(apply, anchor = visibleTile()) {
        const sample = anchor ? anchor.closest(".pvi-tile-batch") : mounted.values().next().value;
        const height = sample && sample.getBoundingClientRect().height;
        const top = anchor && anchor.getBoundingClientRect().top;
        apply();
        if (sample && height) scalePlaceholders(sample.getBoundingClientRect().height / height);
        if (anchor) window.scrollBy(0, anchor.getBoundingClientRect().top - top);
    }
    function scalePlaceholders(scale) {
        if (!Number.isFinite(scale) || scale <= 0 || Math.abs(scale - 1) < 0.001) return;
        for (const batch of batches.keys()) {
            if (!mounted.has(batch) && batch.style.minHeight) {
                batch.style.minHeight = parseFloat(batch.style.minHeight) * scale + "px";
            }
        }
    }
    results.addEventListener("focusout", event => {
        const batch = event.target.closest(".pvi-tile-batch");
        if (!batch || nearby.has(batch)) return;
        queueMicrotask(() => {
            if (layout.isConnected && !restoring && !nearby.has(batch)) retireBatch(batch);
        });
    });
    const viewportBatches = new IntersectionObserver(entries => {
        if (!layout.isConnected) {
            viewportBatches.disconnect();
            return;
        }
        const growsAbove = entries.some(entry => entry.isIntersecting && !mounted.has(entry.target)
            && entry.boundingClientRect.bottom <= 0);
        const anchor = growsAbove ? visibleTile() : null;
        const top = anchor && anchor.getBoundingClientRect().top;
        for (const entry of entries) {
            const batch = entry.target;
            const reply = batches.get(batch);
            if (!reply || restoring) continue;
            if (entry.isIntersecting) {
                nearby.add(batch);
                if (!mounted.has(batch)) {
                    batch.style.minHeight = "";
                    paintTiles(batch, reply);
                }
            } else {
                nearby.delete(batch);
                retireBatch(batch);
            }
        }
        if (anchor && anchor.isConnected) window.scrollBy(0, anchor.getBoundingClientRect().top - top);
    }, {rootMargin: "650px"});
    function resetBatches() {
        viewportBatches.disconnect();
        releaseThumbnails(results);
        batches.clear();
        grouped.clear();
        foldedPages = 0;
        mounted.clear();
        nearby = new WeakSet();
        restoring = false;
        results.style.paddingTop = "";
        results.style.paddingBottom = "";
        results.replaceChildren();
    }
    function restoreAnchor(tile, position) {
        if (!Number.isFinite(position)) return;
        const scrollRoot = document.scrollingElement;
        const target = window.scrollY + tile.getBoundingClientRect().top - position;
        const maximum = scrollRoot.scrollHeight - window.innerHeight;
        if (target > maximum) {
            results.style.paddingBottom = (parseFloat(results.style.paddingBottom || "0")
                + Math.ceil(target - maximum)) + "px";
        } else if (target < 0) {
            results.style.paddingTop = (parseFloat(results.style.paddingTop || "0") + Math.ceil(-target)) + "px";
        }
        window.scrollBy(0, tile.getBoundingClientRect().top - position);
    }
    function watchBatches() {
        for (const batch of batches.keys()) viewportBatches.observe(batch);
    }

    let resultsRevision = 0;
    let viewTimer;
    function refreshStaleView() {
        if (!batches.size) {
            if (state.browse_version) go({browse_version:null});
            else refreshResults();
            return;
        }
        clearTimeout(viewTimer);
        observer.unobserve(more);
        above.unobserve(earlier);
        if (status.querySelector("button")) return;
        status.textContent = "图库有更新 ";
        status.append(button("更新当前列表", () => {
            const tile = visibleTile();
            if (tile) {
                anchor = {offset: Number(tile.closest(".pvi-tile-batch").dataset.offset), top:tile.getBoundingClientRect().top};
                ctx.state.selectedAsset = tile.dataset.assetId;
                state.offset = anchor.offset;
            }
            state.browse_version = null;
            refreshResults();
        }));
    }

    function ratingControl(item) {
        const group = element("div", "", {class:"vistara-inline-rating vistara-rating-value",
            role:"group", "aria-label":"为 "+item.displayName+" 评分"});
        const status = element("small", "", {role:"status"});
        const path = "pvi/feedback/" + item.id;
        const stars = [1,2,3,4,5].map(value => button("", async()=>{
            for (const star of stars) star.disabled = true;
            status.textContent = "";
            try {
                const previous = await get(path,{});
                if (previous.rating === value && previous.rating === item.rating) return;
                const response = await fetch("/api/"+path,{
                    method:"POST",headers:{"Content-Type":"application/json","Idempotency-Key":crypto.randomUUID()},
                    body:JSON.stringify({expected_revision:previous.revision,rating:value}),
                });
                const result=await response.json();
                if(!response.ok)throw Error(result.description||"评分未能保存。");
                item.rating=result.rating;
                stars.forEach(paintStar);
            }catch(error){status.textContent=error.message;}
            finally{for(const star of stars)star.disabled=false;}
        },value+" 星"));
        function paintStar(star, index) {
            const filled = item.rating > index;
            star.classList.toggle("is-filled", filled);
            star.textContent = filled ? "★" : "☆";
            star.setAttribute("aria-pressed", String(item.rating === index + 1));
        }
        stars.forEach(paintStar);
        group.append(...stars,status);
        return group;
    }

    function appendTiles(reply, prepend = false) {
        return grouped.add(reply.items, prepend, restoring ? ctx.state.selectedAsset : null, (target, items) => {
            const batch = element("div", "", {class:"pvi-tile-batch", "data-offset":reply.offset});
            const part = Object.assign({}, reply, {items});
            batches.set(batch, part);
            if (prepend) target.prepend(batch);
            else target.append(batch);
            const selected = paintTiles(batch, part);
            if (!restoring) viewportBatches.observe(batch);
            return selected;
        });
    }

    function paintTiles(batch, reply) {
        mounted.add(batch);
        const home = JSON.stringify(Object.assign({}, state, {offset: reply.offset}));
        let selected;
        let historyDay = reply.previous_history_at ? day(reply.previous_history_at) : null;
        for (const item of reply.items) {
            if (isHistory && !orderedHistory) {
                const nextDay = day(item.at) || "日期未知";
                if (nextDay !== historyDay) {
                    batch.append(element("h2", nextDay, {class: "vistara-history-date"}));
                    historyDay = nextDay;
                }
            }
            const link = element("a", "", {class: "pvi-library-tile", "data-asset-id": item.id,
                "data-home": home, "data-format": item.format || "", "aria-label": item.displayName,
                href: uri.formatClientLink("post", item.id, {home, source: state.source})});
            const returning=ctx.state.selectedAsset===item.id && anchor;
            const cached=returning && returnThumbnail && returnThumbnail.url===item.thumbnailUrl && reply.home_view && returnThumbnail.version===reply.home_view.version && returnThumbnail.image;
            const img=cached || element("img", "", {"data-thumbnail":item.thumbnailUrl, alt:"", decoding:"async"});
            if(returning){
                returnThumbnail=null;
                img.fetchPriority="high";
                if(!cached)img.src=item.thumbnailUrl;
            }
            function ratio(w, h) {
                if (w > 0 && h > 0) link.style.setProperty("--tile-ratio", Math.min(8, Math.max(0.1, w / h)));
            }
            ratio(item.width, item.height);
            if (!item.width || !item.height) img.addEventListener("load", () => ratio(img.naturalWidth, img.naturalHeight), {once: true});
            link.append(img);
            if (isTags) {
                const caption = element("div", "", {class: "vistara-tile-caption"});
                if (item.width && item.height) caption.append(element("small", item.width + " × " + item.height));
                caption.append(element("span", item.displayName, {title: item.displayName}));
                link.append(caption);
            }
            if (isHistory) {
                const entry = element("div", "", {class: "vistara-history-entry"});
                entry.append(element("strong", item.displayName),
                    element("span", stars(item.previous_rating) + " → " + stars(item.rating), {class: "vistara-rating-value"}),
                    element("time", time(item.at)));
                link.append(entry);
            } else if (isMine) {
                const rating = element("span", item.rating ? stars(item.rating) : "", {class: "vistara-rating-value"});
                const meta = element("small", item.rated_at && state.view === "rated" ? "评于 " + time(item.rated_at)
                    : item.favorite_at ? "收藏于 " + time(item.favorite_at) : "");
                const footer = element("div", "", {class: "vistara-mine-tile-footer"});
                footer.append(element("strong", item.displayName));
                if(state.view!=="rated")footer.append(rating);
                footer.append(meta);
                link.append(footer);
            }
            if (item.event_id) link.dataset.eventId = item.event_id;
            link.addEventListener("pvi-fullscreen-select", () => {
                if (!grouping && !isHistory && !(reply.home_view && reply.home_view.warming)) {
                    require("./pvi_detail_preview.js").rememberPage(home, state.source, reply);
                }
            });
            link.addEventListener("click", () => {
                returnThumbnail=reply.home_view && item.width && item.height && img.complete && img.naturalWidth
                    ? {url:item.thumbnailUrl,version:reply.home_view.version,image:img} : null;
                const mark = {offset: reply.offset, top: link.getBoundingClientRect().top};
                Object.assign(ctx.state, {selectedAsset: item.id, selectedEntry: item.event_id, galleryAnchor: mark});
                if (!grouping && !isHistory && !(reply.home_view && reply.home_view.warming)) {
                    require("./pvi_detail_preview.js").rememberPage(home, state.source, reply);
                }
                saveReturn(home, mark, item.event_id);
            });
            if (ctx.state.selectedAsset === item.id && (!ctx.state.selectedEntry || item.event_id === ctx.state.selectedEntry)) {
                selected = link;
                link.dataset.current = "true";
                link.setAttribute("aria-current", "true");
            }
            if(isMine && state.view==="rated"){
                const card=element("div","",{class:"vistara-rated-card"});
                card.append(link,ratingControl(item));
                batch.append(card);
            }else batch.append(link);
            viewportThumbnails.observe(img);
        }
        return selected;
    }

    let firstOffset = 0;
    let batchSize = 42;
    async function readContinuation(state, current) {
        for (const delay of [250, 750, null]) {
            if (!current()) return null;
            try {
                return await get("pvi/library-items", {state: JSON.stringify(state)});
            } catch (error) {
                if (!current()) return null;
                if (delay === null || ![429, 502, 503, 504].includes(error.status)) throw error;
                await new Promise(resolve => setTimeout(resolve, delay));
            }
        }
        return null;
    }

    const above = new IntersectionObserver(entries => {
        if (entries.some(e => e.isIntersecting)) loadEarlier();
    }, {rootMargin: "120px"});
    function armEarlier() {
        earlier.hidden = firstOffset <= 0;
        if (!earlier.hidden && !restoring) above.observe(earlier);
    }
    async function loadEarlier() {
        if (earlier.hidden || earlier.disabled || !layout.isConnected) return;
        above.unobserve(earlier);
        earlier.disabled = true;
        const revision = resultsRevision;
        try {
            const offset = Math.max(0, firstOffset - batchSize);
            const current = () => layout.isConnected && revision === resultsRevision;
            const reply = await readContinuation(Object.assign({}, state,
                {offset, browse_version: browseView && browseView.version}), current);
            if (!reply || !current()) return;
            if (reply.offset !== offset) { refreshStaleView(); return; }
            const edge = visibleTile() || results.firstElementChild;
            const y = edge.getBoundingClientRect().top;
            results.style.paddingTop = "";
            appendTiles(reply, true);
            firstOffset = offset;
            armEarlier();
            restoreAnchor(edge, y);
        } catch (error) {
            if (revision !== resultsRevision || !layout.isConnected) return;
            if (error.response && error.response.code === "HOME_VIEW_STALE") refreshStaleView();
            else earlier.textContent = "加载失败，点击重试";
        } finally { if (revision === resultsRevision) earlier.disabled = false; }
    }

    let nextOffset = 0;
    let total = 0;
    let busy = false;
    const observer = new IntersectionObserver(entries => {
        if (entries.some(entry => entry.isIntersecting)) loadMore();
    }, {rootMargin: "240px"});
    function armMore() {
        more.hidden = nextOffset >= total;
        observer.unobserve(more);
        const lastSection = grouping && results.lastElementChild;
        const collapsedTail = lastSection && lastSection.querySelector(".vistara-gallery-group-images[hidden]");
        if (!more.hidden && (!collapsedTail || foldedPages < 8) && layout.isConnected && !restoring) observer.observe(more);
    }
    async function loadMore() {
        if (more.hidden || busy || !layout.isConnected) return;
        const revision = resultsRevision;
        const current = () => layout.isConnected && revision === resultsRevision;
        observer.unobserve(more);
        busy = true;
        more.disabled = true;
        more.textContent = "正在加载…";
        try {
            const continuation = Object.assign({}, state, {offset: nextOffset,
                browse_version: browseView && browseView.version});
            const reply = await readContinuation(continuation, current);
            if (!reply || !current()) return;
            if (reply.offset !== nextOffset) { refreshStaleView(); return; }
            const prior = results.lastElementChild;
            const viewportAnchor = results.style.paddingBottom && visibleTile();
            const top = viewportAnchor && viewportAnchor.getBoundingClientRect().top;
            results.style.paddingBottom = "";
            appendTiles(reply);
            if (viewportAnchor) restoreAnchor(viewportAnchor, top);
            const last = results.lastElementChild;
            foldedPages = grouping && last && prior === last && last.querySelector(".vistara-gallery-group-images[hidden]")
                ? foldedPages + 1 : 0;
            total = reply.total_count;
            nextOffset = reply.items.length ? reply.offset + reply.limit : total;
            more.textContent = "继续加载图片";
            armMore();
        } catch (error) {
            if (!current()) return;
            if (error.response && error.response.code === "HOME_VIEW_STALE") refreshStaleView();
            else more.textContent = "加载失败，点击重试";
        } finally {
            if (current()) { busy = false; more.disabled = false; }
        }
    }
    function refreshResults() {
        if (!layout.isConnected) return;
        above.unobserve(earlier);
        earlier.hidden = true;
        earlier.disabled = false;
        observer.unobserve(more);
        busy = false;
        more.disabled = false;
        more.hidden = true;
        more.textContent = "继续加载图片";
        clearTimeout(viewTimer);
        const revision = ++resultsRevision;
        const current = () => layout.isConnected && revision === resultsRevision;
        const params = {state: JSON.stringify(state)};
        if (anchor && ctx.state.selectedAsset && !isMine) params.resume = ctx.state.selectedAsset;
        // Only this snapshotless Home read may be replayed. Posts navigation and
        // writes still use their original snapshot/revision checks.
        const validationDelays = [250, 500, 1000, 2000, 4000, 5000];
        const revisionDelays = [0, 16, 32, 64, 125, 250, 500];
        const deadline = performance.now() + 40000;
        async function load() {
            let transportRetries=0;
            for (let attempt=0;current();attempt++) {
                try {
                    return await get("pvi/library-items", params);
                } catch (error) {
                    if (!current()) return;
                    const code = error.response && error.response.code;
                    // Only replay this read while its route is still current.
                    if(!error.response && !error.status && transportRetries<2){
                        transportRetries++;
                        await new Promise(resolve=>setTimeout(resolve,50*transportRetries));
                        continue;
                    }
                    const validating = code === "TAG_PROJECTION_VALIDATING" && !state.browse_version;
                    const delays=validating?validationDelays:revisionDelays;
                    const delay=delays[Math.min(attempt,delays.length-1)];
                    if ((!validating && code !== "QUERY_CONTEXT_CHANGED")
                            || performance.now() + delay >= deadline) throw error;
                    status.textContent = validating
                        ? "正在核验标签，将自动重试…"
                        : "图库正在更新，将自动重试…";
                    await new Promise(resolve => setTimeout(resolve, delay));
                    if (!current()) return;
                }
            }
        }
        load().then(reply => {
        if (!reply || !current()) return;
        resetBatches();
        restoring = Boolean(anchor);
        state.offset = reply.offset;
        browseView = reply.home_view;
        if (updateMine) updateMine(reply);
        status.textContent = reply.total_count + (isHistory ? " 条记录" : isMine ? " 张" : " 张匹配")
            + (browseView && browseView.updating ? " · 图库正在更新" : "");
        firstOffset = reply.offset;
        batchSize = reply.limit;
        const selected = appendTiles(reply);
        const resumeFailed = Boolean(anchor && (!selected || reply.resume_found === false));
        if (resumeFailed) {
            anchor = null;
            delete ctx.state.galleryAnchor;
            delete ctx.state.selectedAsset;
            delete ctx.state.selectedEntry;
            restoring = false;
        }
        if (!reply.total_count && isMine) results.replaceChildren(mine.empty(state));
        else if (!reply.total_count) {
            const empty = element("div", "", {class: "vistara-empty"});
            empty.append(icon("picture-o"), element("h2", "没有匹配的图片"),
                element("p", "试试调整搜索条件或切换浏览范围。"));
            results.replaceChildren(empty);
        }
        nextOffset = reply.offset + reply.limit;
        total = reply.total_count;
        armMore();
        function restorePosition() {
            armEarlier();
            requestAnimationFrame(() => {
                if (!current()) return;
                if (resumeFailed) {
                    const fallback = Array.from(results.querySelectorAll(".pvi-library-tile"))
                        .find(tile => tile.getClientRects().length);
                    const reason = reply.resume_found === false
                        ? "原图已不在当前结果中" : "未能定位到原图";
                    status.textContent += " · " + reason + (fallback ? "，已定位到本页第一张图片。"
                        : !reply.total_count ? "，当前没有匹配图片。" : "。");
                    status.tabIndex = -1;
                    if (fallback) {
                        fallback.scrollIntoView({block: "nearest"});
                        fallback.focus({preventScroll: true});
                    } else {
                        status.focus();
                    }
                    watchBatches();
                    armMore();
                    armEarlier();
                } else if (selected && anchor) {
                    // Resolve the intrinsic heights before using a viewport-relative anchor.
                    for (const batch of results.children) batch.style.contentVisibility = "visible";
                    restoreAnchor(selected, anchor.top);
                    selected.focus({preventScroll: true});
                    requestAnimationFrame(() => {
                        if (!current()) return;
                        for (const batch of results.children) batch.style.contentVisibility = "";
                        restoreAnchor(selected, anchor.top);
                        restoring = false;
                        watchBatches();
                        armMore();
                        // Ignore the scroll events generated by restoration itself.
                        setTimeout(() => {
                            if (current()) {
                                armEarlier();
                                loadEarlier();
                            }
                        }, 450);
                    });
                } else {
                    window.scrollTo(0, ctx.state.scrollY || 0);
                    if (selected) {
                        selected.scrollIntoView({block: "nearest"});
                        selected.focus({preventScroll: true});
                    }
                    restoring = false;
                    watchBatches();
                    armMore();
                    armEarlier();
                }
            });
        }
        restorePosition();
        if (browseView && browseView.warming && !reply.items.length && !state.offset && !anchor) {
            viewTimer = setTimeout(refreshResults, 1000);
        } else if (browseView) {
            const version = browseView.version;
            const check = async () => {
                if (!current()) return;
                try {
                    if (!document.hidden) await get("pvi/home-view", {view: version}, {noProgress:true});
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
        resetBatches();status.textContent=error.message||"读取失败";
        status.append(button("重新读取",refreshResults));
    });
    }
    layout.addEventListener("pvi-words-changed",refreshResults);
    require("./util/views.js").monitorNodeRemoval(layout, () => {
        viewportBatches.disconnect();
        above.disconnect();
        observer.disconnect();
        clearTimeout(viewTimer);
        batches.clear();
        mounted.clear();
    });
    refreshResults();
}

function register(appRouter) {
    appRouter.enter([], render);
}

module.exports = {folderScopes, mountFolderScope, galleryOrdering, gallerySections, register, returnFromDetail};
