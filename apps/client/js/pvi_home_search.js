"use strict";

const {element, button, select, get, scopes, termsOf, replaceTerms} = require("./pvi_browse.js");

const templates = [
    ["$digikam:", "筛选 digiKam 标签路径", "主题/风景"],
    ["$digikam_rating:", "筛选 digiKam 评分", ">=4"],
    ["$tag:", "加入标签", "长发"], ["$-tag:", "排除标签", "武器"],
    ["$folder:", "筛选文件夹", "黑暗精灵"], ["$-folder:", "排除文件夹", "黑暗精灵/壁纸"],
    ["$name:", "筛选文件名", "portrait"], ["$-name:", "排除文件名", "portrait"],
    ["$date:", "筛选导入日期", "2026-11-19"], ["$-date:", "排除导入日期", "2026-11-19..2026-11-21"],
    ["$score:", "筛选评分", ">=4"], ["$-score:", "排除评分", "4"],
    ["$favorite:", "筛选收藏", "yes"], ["$-favorite:", "排除收藏", "yes"],
    ["$tagged:yes", "仅已打标", ""], ["$tagged:no", "仅未打标", ""],
    ["$-tagged:yes", "排除已打标", ""], ["$-tagged:no", "排除未打标", ""],
];

function tokens(value, finish) {
    let word = "", quoted = false, escaped = false;
    const ready = [];
    for (const c of value) {
        if (c === '"' && !escaped) quoted = !quoted;
        if (/\s/.test(c) && !quoted) {
            if (word) ready.push(word);
            word = "";
        } else word += c;
        escaped = quoted && c === "\\" && !escaped;
    }
    if (finish) {
        if (quoted) throw new Error("请闭合双引号。");
        if (word) ready.push(word);
        word = "";
    }
    return {ready, remainder: word};
}

function unquote(value) {
    return value[0] === '"' ? JSON.parse(value) : value;
}

function calendarDate(value) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) throw new Error("日期使用 YYYY-MM-DD，可用 .. 连接起止日期。");
    const [year, month, day] = value.split("-").map(Number);
    const date = new Date(0);
    date.setFullYear(year, month - 1, day);
    date.setHours(0, 0, 0, 0);
    if (date.getFullYear() !== year || date.getMonth() !== month - 1 || date.getDate() !== day) {
        throw new Error("日期无效，请核对年月日。");
    }
    return date;
}

function parseWord(word) {
    const command = word[0] === "$" ? /^\$(-?)(tag|digikam|digikam_rating|folder|name|date|score|favorite|tagged):(.+)$/i.exec(word) : null;
    if (word[0] === "$" && !command) throw new Error("请输入完整命令，或从高级搜索选择模板。");
    const field = command ? command[2].toLowerCase() : "tag";
    const value = unquote(command ? command[3] : word).normalize("NFC").trim();
    if (!value || [...value].length > 128) throw new Error("每项条件必须为 1–128 字。");
    const term = {field, value, group: command && command[1] ? "exclude" : "include"};
    if (field === "date") {
        const parts = value.split("..");
        const start = calendarDate(parts[0]), end = calendarDate(parts[1] || parts[0]);
        if (parts.length > 2 || (parts.length === 2 && !parts[1]) || end < start) throw new Error("日期范围无效。");
        end.setDate(end.getDate() + 1);
        term.start = start.toISOString();
        term.before = end.toISOString();
    }
    if (["score", "digikam_rating"].includes(field) && !/^(?:[<>]=?|=)?[1-5]$/.test(value)) throw new Error("评分使用 1–5，也可以输入 >=4 等条件。");
    if (["tagged", "favorite"].includes(field) && !["yes", "no"].includes(value)) throw new Error("请填写 yes 或 no。");
    return term;
}

function labelOf(term) {
    if (["tag", "raw_tag", "canonical"].includes(term.field)) return (term.group === "exclude" ? "排除 " : "") + term.value;
    if (term.field === "digikam") return (term.group === "exclude" ? "排除 " : "") + "digiKam · " + (term.label || term.value);
    const names = {folder: "文件夹", name: "文件名", date: "导入日期", score: "评分", digikam_rating: "digiKam 评分"};
    if (term.field in names) return (term.group === "exclude" ? "排除 " : "") + names[term.field] + " " + term.value;
    const yes = term.value === "yes";
    const value = term.field === "favorite" ? (yes ? "已收藏" : "未收藏") : (yes ? "已打标" : "未打标");
    return (term.group === "exclude" ? "排除 " : "") + value;
}

function installHomeSearch(host, form, draft, parameters, navigate, browseVersion, resultBar, conditionsHost) {
    const applied = termsOf(parameters);
    const orientations = {landscape: "横图", square: "方图", portrait: "竖图"};
    const activeOrientation = applied.find(term => term.field === "orientation" && term.group === "include");
    const layoutFilter = select("画面比例", Object.assign({any: "不限比例"}, orientations),
        activeOrientation && activeOrientation.value);
    const quickFavorite = term => term.field === "favorite" && term.value === "yes" && term.group === "include";
    const favorite = element("input", "", {type: "checkbox"});
    favorite.checked = applied.some(quickFavorite);
    const favoriteLabel = element("label", "仅收藏", {class: "pvi-lib-check"});
    favoriteLabel.prepend(favorite);
    let pending = [], options = [], active = -1, generation = 0, composing = false, timer;
    const source = select("模型范围", scopes, parameters.source);
    const mode = select("匹配方式", {AND: "全部满足", OR: "任一满足"}, parameters.mode);
    const layout = element("div", "", {class: "pvi-home-entry"});
    const chips = element("div", "", {class: "pvi-draft-chips", "aria-label": "待搜索标签"});
    const menu = element("ul", "", {id: "pvi-home-suggestions", class: "pvi-command-menu", role: "listbox", "aria-label": "搜索候选", hidden: ""});
    const appliedChips = element("div", "", {class: "pvi-conditions", "aria-label": "当前筛选"});
    const error = element("p", "", {role: "alert"});
    const suggestionStatus = element("small", "", {role: "status", hidden: ""});
    const more = element("details", "", {class: "pvi-search-disclosure"});
    const summary = element("summary", conditionsHost ? "高级" : "筛选");
    const filterPanel = element("div", "", {class: "pvi-search-filter-panel"});
    if (!conditionsHost) filterPanel.append(layoutFilter.wrapper);
    filterPanel.append(favoriteLabel, mode.wrapper, button("高级搜索", () => {
        more.open = false;
        enterCommands();
    }));
    more.append(summary, filterPanel);
    more.addEventListener("keydown", event => {
        if (event.key !== "Escape" || !more.open) return;
        event.preventDefault();
        more.open = false;
        summary.focus();
    });
    const shortcut = element("kbd", "Ctrl K", {"aria-hidden": "true"});
    layout.append(element("i", "", {class: "fa fa-search", "aria-hidden": "true"}), chips, draft, shortcut, menu);
    form.prepend(layout);
    form.append(source.wrapper, more);
    if (conditionsHost) conditionsHost.prepend(appliedChips);
    else resultBar.insertBefore(appliedChips, resultBar.children[1] || null);
    host.append(suggestionStatus, error);
    draft.setAttribute("aria-label", "输入标签");
    draft.setAttribute("role", "combobox");
    draft.setAttribute("aria-autocomplete", "list");
    draft.setAttribute("aria-controls", menu.id);
    draft.setAttribute("autocomplete", "off");
    draft.placeholder = "搜索标签、别名、英文原词或 $name:文件名";

    const go = next => navigate(replaceTerms({source: source.input.value, mode: mode.input.value}, next));
    function addPending(items) {
        const next = [...pending, ...items];
        if (applied.length + next.length > 12) throw new Error("最多十二项筛选。");
        pending = next;
        drawChips();
    }
    function drawChips() {
        chips.replaceChildren();
        for (const [index, term] of pending.entries()) {
            const chip = element("span", term.field === "orientation" ? orientations[term.value] : labelOf(term), {class: "pvi-chip"});
            chip.append(button("×", () => {pending.splice(index, 1); drawChips(); draft.focus();}, "移除待搜索 " + term.value));
            chips.append(chip);
        }
    }
    function showMenu(entries) {
        suggestionStatus.hidden = true;
        suggestionStatus.textContent = "";
        options = entries;
        active = -1;
        menu.replaceChildren();
        menu.hidden = !entries.length;
        draft.setAttribute("aria-expanded", String(!menu.hidden));
        draft.removeAttribute("aria-activedescendant");
        for (const [index, entry] of entries.entries()) {
            const row = element("li", "", {id: "pvi-command-" + index, role: "option", "aria-selected": "false"});
            const label = element("span", entry.label);
            if (entry.icon) label.prepend(element("i", "", {class: entry.icon, "aria-hidden": "true"}), " ");
            row.append(label);
            if (entry.detail) row.append(element("small", entry.detail));
            row.addEventListener("pointerdown", e => e.preventDefault());
            row.addEventListener("click", entry.action);
            menu.append(row);
        }
    }
    function enterCommands() {
        if (!draft.value.startsWith("$")) draft.value = "$";
        draft.focus();
        suggestions();
    }
    function completeValue(field, group, input, revision) {
        const prefix = "$" + (group === "exclude" ? "-" : "") + field + ":";
        const q = input.replace(/^"/, "").replace(/"$/, "");
        function display(rows) {
            if (generation !== revision || !draft.isConnected || document.activeElement !== draft) return;
            showMenu(rows.slice(0, 8).map(({label, term}) => ({
                label: prefix + label, action: () => {
                    try {
                        addPending([Object.assign({}, term, {group})]);
                        draft.value = "";
                        draft.focus();
                        showMenu([]);
                    } catch (err) { error.textContent = err.message; }
                },
            })));
        }
        showMenu([]);
        if (["favorite", "tagged", "score", "digikam_rating", "date"].includes(field)) {
            const today = new Date();
            const localDate = new Date(today.getTime() - today.getTimezoneOffset()*60000).toISOString().slice(0,10);
            const values = field === "date" ? [localDate] : ["favorite","tagged"].includes(field)
                ? ["yes","no"] : [1,2,3,4,5].map(n => (q.match(/^[<>]=?|^=/) || [""])[0] + n);
            display(values.filter(value => value.startsWith(q)).map(value => ({label:value, term:parseWord(prefix + value)})));
            return;
        }
        if (!q || q.length > 128) return;
        timer = setTimeout(async () => {
            try {
                if (field === "digikam") {
                    const {call} = require("./pvi_workstation.js");
                    const data = await call("digikam_import_labels", null, {}, {q});
                    display(data.items.map(row => ({label:row.label, term:{field,value:row.tag_key,label:row.label}})));
                } else if (field === "tag") {
                    const params = {source:source.input.value,q};
                    const version = browseVersion();
                    if (version) params.home_view = version;
                    const data = await get("pvi/tag-index", params);
                    display(data.items.map(row => ({label:row.raw_tag,term:{field:row.field,value:row.value}})));
                } else {
                    const data = await get("pvi/path-suggestions", {field,q});
                    display(data.items.map(value => ({label:value,term:{field,value}})));
                }
            } catch (_) { display([]); }
        }, 220);
    }
    function suggestions() {
        clearTimeout(timer);
        const revision = ++generation;
        const query = draft.value.trim();
        if (query.startsWith("$")) {
            const command = /^\$(-?)(tag|digikam|digikam_rating|folder|name|date|score|favorite|tagged):(.*)$/i.exec(query);
            if (command) {
                completeValue(command[2].toLowerCase(), command[1] ? "exclude" : "include", command[3], revision);
                return;
            }
            const prefix = query.split(":")[0].toLowerCase();
            showMenu(templates.filter(([value]) => value.startsWith(prefix)).map(([value, label, example]) => ({
                label: value + (example || ""), detail: label,
                action: () => {
                    draft.value = value;
                    draft.focus();
                    suggestions();
                },
            })));
            return;
        }
        const advanced = {label: "高级搜索", icon: "fa fa-search", action: enterCommands};
        showMenu([advanced]);
        if (!query || query[0] === '"') return;
        suggestionStatus.textContent = "正在查找标签…";
        suggestionStatus.hidden = false;
        timer = setTimeout(async () => {
            try {
                const params = {source: source.input.value, q: query};
                const version = browseVersion();
                if (version) params.home_view = version;
                const result = await get("pvi/tag-index", params);
                if (generation !== revision || !draft.isConnected || document.activeElement !== draft) return;
                showMenu([advanced, ...result.items.slice(0, 8).map(row => ({
                    label: row.raw_tag, detail: [row.name, ...row.aliases].filter(Boolean).join(" · "),
                    action: () => {
                        try {
                            addPending([{value: row.value, field: row.field, group: "include"}]);
                            draft.value = "";
                            draft.focus();
                            showMenu([]);
                        } catch (err) {
                            error.textContent = err.message;
                        }
                    },
                }))]);
            } catch (_) {
                if (generation === revision && draft.isConnected) showMenu([advanced]);
            }
        }, 220);
    }
    function onInput() {
        if (composing) return;
        error.textContent = "";
        try {
            const parsed = tokens(draft.value, false);
            if (parsed.ready.length) {
                addPending(parsed.ready.map(parseWord));
                draft.value = parsed.remainder;
                if (!parsed.remainder) {
                    clearTimeout(timer);
                    ++generation;
                    showMenu([]);
                    return;
                }
            }
        } catch (err) {
            error.textContent = err.message;
        }
        suggestions();
    }
    draft.addEventListener("compositionstart", () => {composing = true;});
    draft.addEventListener("compositionend", () => {composing = false; onInput();});
    draft.addEventListener("input", event => {if (!event.isComposing) onInput();});
    draft.addEventListener("focus", suggestions);
    host.addEventListener("focusout", event => {
        if (!host.contains(event.relatedTarget)) {
            ++generation;
            showMenu([]);
        }
    });
    draft.addEventListener("keydown", event => {
        if (event.isComposing || composing || event.keyCode === 229) return;
        if (event.key === "Escape") {
            ++generation;
            showMenu([]);
        } else if (options.length && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
            event.preventDefault();
            active = event.key === "ArrowDown" ? (active + 1) % options.length : (Math.max(0, active) + options.length - 1) % options.length;
            for (const [index, row] of Array.from(menu.children).entries()) row.setAttribute("aria-selected", String(index === active));
            draft.setAttribute("aria-activedescendant", menu.children[active].id);
            menu.children[active].scrollIntoView({block: "nearest"});
        } else if (event.key === "Tab" && !event.shiftKey && draft.value.startsWith("$")
                && options.length && (active >= 0 || options.length === 1)) {
            event.preventDefault();
            options[active >= 0 ? active : 0].action();
        } else if (event.key === "Enter" && active >= 0) {
            event.preventDefault();
            options[active].action();
        } else if (event.key === "Backspace" && !draft.value && pending.length) {
            pending.pop();
            drawChips();
        }
    });
    form.addEventListener("submit", event => {
        event.preventDefault();
        if (composing) return;
        try {
            addPending(tokens(draft.value, true).ready.map(parseWord));
            const next = [...applied, ...pending];
            const unique = new Map(next.map(term => [JSON.stringify([term.field, term.value, term.group, term.start, term.before]), term]));
            go([...unique.values()]);
        } catch (err) {
            error.textContent = err.message;
        }
    });
    for (const [index, term] of applied.entries()) {
        const chip = element("span", term.field === "orientation" ? orientations[term.value] : labelOf(term), {class: "pvi-chip"});
        chip.append(button("×", () => go(applied.filter((_, i) => i !== index)), "移除 " + term.value));
        appliedChips.append(chip);
    }

    function applyScope() {
        if (!pending.length && !draft.value.trim()) go(applied);
    }
    source.input.addEventListener("change", applyScope);
    mode.input.addEventListener("change", applyScope);
    function applyQuickFilters() {
        const terms = applied.filter(term => !(term.field === "orientation" && term.group === "include") && !quickFavorite(term));
        if (layoutFilter.input.value !== "any") terms.push({field: "orientation", value: layoutFilter.input.value, group: "include"});
        if (favorite.checked) terms.push({field: "favorite", value: "yes", group: "include"});
        if (terms.length > 12) {
            error.textContent = "最多十二项筛选。";
            return;
        }
        go(terms);
    }
    layoutFilter.input.addEventListener("change", applyQuickFilters);
    favorite.addEventListener("change", applyQuickFilters);
    drawChips();
}

module.exports = {installHomeSearch};
