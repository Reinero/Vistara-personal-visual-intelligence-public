"use strict";

const api = require("./api.js");
const router = require("./router.js");
const uri = require("./util/uri.js");
const topNavigation = require("./models/top_navigation.js");
const settings = require("./models/settings.js");

const scopes = { any: "任一活动来源", wd: "仅 WD", pixai: "仅 PixAI", all: "共同支持" };
const modelNames = { wd: "WD", pixai: "PixAI" };
const categories = {
    general: "普通", character: "角色", copyright: "作品",
    artist: "画师", meta: "元数据", rating: "分级",
};
const matches = { exact: "精确命中", prefix: "前缀匹配", other: "其他文字匹配" };

function element(tag, text, attributes = {}) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
    return node;
}

function select(label, options, value) {
    const wrapper = element("label", label, {class: "pvi-label"});
    const input = element("select", "", {"aria-label": label});
    for (const [key, text] of Object.entries(options)) input.append(element("option", text, {value: key}));
    input.value = value || Object.keys(options)[0];
    wrapper.append(input);
    return {wrapper, input};
}

function button(text, action, label = text) {
    const node = element("button", text, {type: "button", "aria-label": label, title: label});
    node.addEventListener("click", action);
    return node;
}

function get(path, params) {
    return api.get(uri.formatApiLink(...path.split("/"), params));
}

function termsOf(parameters) {
    try {
        const terms = JSON.parse(parameters.terms || "null");
        if (Array.isArray(terms)) return terms.filter(term => term && typeof term.value === "string");
    } catch (_) {
        // The service reports malformed URL conditions.
    }
    return parameters.query ? [{field: "tag", value: parameters.query, group: "include"}] : [];
}

function replaceTerms(parameters, terms) {
    return {source: parameters.source || "any", mode: parameters.mode || "AND", terms: JSON.stringify(terms)};
}

function homeUrl(state) {
    return "/?" + new URLSearchParams({state: JSON.stringify(state)});
}

function applyTerm(parameters, term, action) {
    const home = parameters.home && JSON.parse(parameters.home);
    if (home) parameters = home;
    const terms = action === "new" ? [] : termsOf(parameters);
    const next = Object.assign({}, term, {group: {new: "include", add: "refine", omit: "exclude"}[action]});
    if (!terms.some(row => row.value === next.value && row.field === next.field && row.group === next.group)) {
        terms.push(next);
    }
    const filters = replaceTerms(action === "new" ? Object.assign({}, parameters, {mode: "AND"}) : parameters, terms);
    if (home) {
        const area = home.tab === "mine" ? {library: null, directory: null, start: null, before: null, unknown: false} : {};
        router.show(homeUrl(Object.assign({}, home, area, filters, {tab: "tags", offset: 0})));
    } else {
        router.show(homeUrl(Object.assign({tab:"tags"}, filters)));
    }
}

function installSearch(host, form, draft, parameters, navigate) {
    const terms = termsOf(parameters);
    const mode = select("匹配方式", {AND: "全部满足", OR: "任一满足"}, parameters.mode);
    const source = select("模型范围", scopes, parameters.source);
    const sort = select("浏览顺序", {
        imported_desc: "导入日期 · 新到旧", imported_asc: "导入日期 · 旧到新",
        name_asc: "文件名 · 升序", name_desc: "文件名 · 降序", tags: "发布标签 · 字母顺序",
    }, parameters.sort);
    const controls = element("div", "", {class: "pvi-search-actions"});
    const conditions = element("div", "", {class: "pvi-conditions", "aria-label": "当前筛选"});
    const error = element("p", "", {role: "alert"});
    const go = next => navigate(Object.assign({sort: sort.input.value}, replaceTerms({source: source.input.value, mode: mode.input.value}, next)));
    let pendingSuggestion;
    const datalist = element("datalist", "", {id: "pvi-suggestions"});
    draft.setAttribute("list", datalist.id);
    draft.setAttribute("aria-label", "输入标签");
    draft.placeholder = "中文、别名或英文原词";
    draft.addEventListener("input", () => {
        clearTimeout(pendingSuggestion);
        const q = draft.value.trim();
        datalist.replaceChildren();
        if (!q || q.startsWith("$")) return;
        pendingSuggestion = setTimeout(async () => {
            try {
                const result = await get("pvi/tag-index", {source: source.input.value, q});
                if (draft.isConnected && draft.value.trim() === q) {
                    datalist.replaceChildren(...result.items.slice(0, 12).map(row =>
                        element("option", [row.name, ...row.aliases].filter(Boolean).join(" · "), {value: row.raw_tag})
                    ));
                }
            } catch (_) {
                // Explicit lookup and search still report service errors.
            }
        }, 250);
    });
    const add = group => {
        let value = draft.value.trim().normalize("NFC");
        if (!value) return;
        if (value.startsWith("$")) {
            const parsed = /^\$(-?)tag:([^\s$]+)$/.exec(value);
            if (!parsed) {
                error.textContent = "每次输入一个标签，例如 $tag:long_hair 或 $-tag:long_hair。";
                return;
            }
            group = parsed[1] ? "exclude" : "include";
            value = parsed[2];
        }
        if (terms.length >= 12 || [...value].length > 128) {
            error.textContent = "最多十二项筛选，每项最多 128 字。";
            return;
        }
        go([...terms, {value, field: "tag", group}]);
    };
    form.addEventListener("submit", event => { event.preventDefault(); add("include"); });
    controls.append(button("排除标签", () => add("exclude")), mode.wrapper, source.wrapper, sort.wrapper,
        element("small", "F11 或右键查看原图 · ← → 切图"));
    sort.input.addEventListener("change", () => go(terms));
    for (const [index, term] of terms.entries()) {
        const text = term.group === "exclude" ? "排除 " + term.value : term.value;
        const chip = element("span", text, {class: term.group === "exclude" ? "pvi-chip pvi-negative" : "pvi-chip"});
        chip.append(button("×", () => go(terms.filter((_, i) => i !== index)), "移除 " + term.value));
        conditions.append(chip);
    }
    const excluded = terms.map(term => term.group).lastIndexOf("exclude");
    if (excluded !== -1) {

        conditions.append(button("撤销排除", () => go(terms.filter((_, index) => index !== excluded))));
    }
    mode.input.addEventListener("change", () => go(terms));
    source.input.addEventListener("change", () => go(terms));
    host.append(controls, conditions, error, datalist);
}

function tagRow({raw,names,category,count,support},action){
    const hint=[categories[category]||"未分类",support,...(names||[])].filter(Boolean).join(" · ");
    const row=element("li","",{"data-raw-tag":raw,"data-category":category,title:hint});
    const line=element("div","",{class:"pvi-tag-line"});
    const label=raw+(count>0?" ("+count+")":"");
    const item=button(label,()=>action("new"),"搜索 "+raw);
    item.title=hint;line.append(item);row.append(line);return row;
}

function compactTagRow(row,parameters){
    return tagRow({raw:row.raw_tag,names:[row.name,...row.aliases],category:row.category,count:row.count,
        support:row.support},action=>applyTerm(parameters,{field:row.field,value:row.value},action));
}

function renderCompactTags(host, rows, parameters, commonUnknown) {
    const order = ["artist", "character", "copyright", "general", "meta", "rating"];
    const matching = rows.some(row => row.match_kind);
    for (const match of matching ? Object.keys(matches) : [null]) {
        const subset = rows.filter(row => row.match_kind === match);
        if (!subset.length) continue;
        if (match) host.append(element("h3", matches[match], {class: "pvi-compact-match"}));
        for (const category of [...order, "unknown"]) {
            const group = subset.filter(row => (order.includes(row.category) ? row.category : "unknown") === category);
            if (!group.length) continue;
            const title = categories[category] || "未分类";
            host.append(element("h4", title, {class: "pvi-compact-category", "data-category": category}));
            const list = element("ul", "", {class: "pvi-compact-rows", "aria-label": title});
            list.append(...group.map(row => compactTagRow(Object.assign({commonUnknown}, row), parameters)));
            host.append(list);
        }
    }
}

function sidebar(host, parameters, {assetId, projection, alias} = {}) {
    const panel = element("aside", "", {
        class: assetId ? "pvi-compact-tags" : "pvi-tag-panel",
        "aria-label": assetId ? "当前图片标签" : "发布标签侧栏",
    });
    const title = element("h2", assetId ? "标签" : "发布标签", {
        title: "括号内是当前图片的去重标签数",
    });
    const form = element("form", "", {class: "pvi-panel-form"});
    const input = element("input", "", {"aria-label": "查找发布标签", maxlength: "128"});
    const submit = element("button", "查找", {type: "submit"});
    const list = element(assetId ? "div" : "ul", "", {class: assetId ? "pvi-compact-groups" : "pvi-tag-rows"});
    const status = element("p", "", {role: "status"});
    const more = button("下一页标签", () => load(cursor));
    more.hidden = true;
    form.append(input, submit);
    const scope = element("p", (assetId ? "数字为全库命中 · " : "全库 · ") + scopes[parameters.source || "any"]);
    panel.append(title);
    if(assetId)panel.append(scope);
    if (assetId) {
        const find = element("details", "", {class: "pvi-compact-find"});
        find.append(element("summary", "查找当前图标签"), form);
        panel.append(find);
    }
    panel.append(status, list, more);
    if (!assetId) panel.append(form);
    if (assetId) host.append(panel);
    else host.prepend(panel);
    let cursor = null, serial = 0;
    async function load(start) {
        const version = ++serial;
        list.replaceChildren();
        more.hidden = true;
        status.textContent = "正在读取…";
        try {
            const result = await get("pvi/tag-index", {
                source: parameters.source || "any", q: input.value.trim(), cursor: start,
                asset_id: assetId, projection, alias: alias == null ? undefined : String(alias),
            });
            if (version !== serial || !panel.isConnected) return;
            const names = id => modelNames[result.models[id]] || result.models[id] || id;
            status.textContent = result.items.length ? "" : "没有匹配的发布标签";
            if (assetId) {
                title.textContent = "标签（" + result.asset_tag_count + "）";
                const shared = result.common_unknown;
                renderCompactTags(list, result.items.map(r=>Object.assign({},r,{support:r.source_ids.map(names).join(" · ")})), parameters, shared);
            } else for (const row of result.items) {
                const tagElement = tagRow({
                    raw: row.raw_tag, names: [row.name, ...row.aliases].filter(Boolean), category: row.category,
                    count: row.count, support: row.source_ids.map(names).join(" · "),
                    unknown: result.common_unknown === null ? row.unknown : 0, kind: row.match_kind,
                }, action => applyTerm(parameters, {field: row.field, value: row.value}, action));
                require("./pvi_tag_home.js").candidateMenu(tagElement,row.raw_tag);
                list.append(tagElement);
            }
            cursor = result.next_cursor;
            more.hidden = !cursor;
        } catch (error) {
            if (version === serial) status.textContent = error.message;
        }
    }
    if (!assetId && host.closest(".pvi-library")) host.closest(".pvi-library").addEventListener("pvi-words-changed",()=>load());
    form.addEventListener("submit", event => { event.preventDefault(); load(); });
    load();
}

function feedback(host, assetId) {
    const panel = element("section", "", {class: "pvi-feedback", "aria-label": "图片个人状态"});
    const actions = element("div", "", {class: "pvi-feedback-actions"});
    const status = element("small", "正在读取个人状态…", {role: "status"});
    let state = null;
    const stars = [1, 2, 3, 4, 5].map(value => button("☆", () => save({rating: value}), value + " 星"));
    const clear = button("清除", () => save({rating: null}), "清除评分");
    const favorite = button("♡", () => save({favorite: !state.favorite}), "收藏图片");
    for (const star of stars) star.className = "pvi-star";
    favorite.className = "pvi-heart";
    actions.append(...stars, favorite, clear);
    panel.append(actions, status);
    host.append(panel);
    const controls = [...stars, favorite, clear];
    const path = "pvi/feedback/" + assetId;
    function render() {
        for (const control of controls) control.disabled = !state;
        if (!state) return;
        for (const [index, star] of stars.entries()) {
            star.textContent = state.rating >= index + 1 ? "★" : "☆";
            star.setAttribute("aria-pressed", String(state.rating === index + 1));
        }
        clear.disabled = state.rating === null;
        const label = state.favorite ? "取消收藏" : "收藏图片";
        favorite.textContent = state.favorite ? "♥ 1" : "♡ 0";
        favorite.setAttribute("aria-pressed", String(state.favorite));
        favorite.setAttribute("aria-label", label);
        favorite.title = label;
    }
    async function load(message) {
        try {
            state = await get(path, {});
            status.textContent = message || "";
        } catch (error) {
            state = null;
            status.textContent = error.message || "个人状态暂不可读取";
        }
        render();
    }
    async function save(change) {
        if (!state) return;
        for (const control of controls) control.disabled = true;
        status.textContent = "正在保存…";
        try {
            const result = await fetch("/api/" + path, {
                method: "POST",
                headers: {"Content-Type": "application/json", "Idempotency-Key": crypto.randomUUID()},
                body: JSON.stringify(Object.assign({expected_revision: state.revision}, change)),
            });
            const data = await result.json();
            if (!result.ok) throw new Error(data.description || "个人状态保存失败");
            state = data;
            status.textContent = "已保存";
            render();
        } catch (error) {
            await load(error.message || "保存结果待确认，已重新读取");
        }
    }
    render();
    load();
}

function postTags(host, parameters, assetId, projection) {
    feedback(host, assetId);
    sidebar(host, parameters, {assetId, projection});
    const panel = element("details", "", {class: "pvi-provenance", "aria-label": "逐模型发布标签"});
    panel.append(element("summary", "模型来源与分数"));
    host.append(panel);
    panel.addEventListener("toggle", () => {
        if (!panel.open || panel.dataset.loaded) return;
        panel.dataset.loaded = "true";
        get("pvi/published/" + assetId, {projection}).then(result => {
        if (!panel.isConnected) return;
        for (const source of result.sources) {
            const key = result.models[source.source_id];
            const group = element("details", "", {"data-source-id": source.source_id});
            group.dataset.coverage = source.coverage;
            group.append(element("summary", (modelNames[key] || key || source.source_id)
                + " · " + (source.coverage === "READY" ? source.tags.length + " 个已发布标签" : "尚无发布结果")));
            const tags = element("ul", "", {class: "pvi-model-scores"});
            for (const tag of source.tags) {
                const score = Number.isFinite(tag.score) ? tag.score.toFixed(3) : "未提供";
                tags.append(element("li", tag.raw_tag + " · " + score, {"data-raw-tag": tag.raw_tag}));
            }
            group.append(tags);
            panel.append(group);
        }
        }).catch(error => panel.append(element("p", error.message, {role: "alert"})));
    });
}

function register(appRouter) {
    require("./pvi_fullscreen.js").register();

    document.body.classList.toggle("darktheme", settings.get().darkTheme === true);
    require("./pvi_tag_home.js").watchIngest();
    appRouter.enter(["setting"], () => require("./pvi_tag_home.js").setting());

}

module.exports = {installSearch, sidebar, postTags, register, element, button, select, get, scopes, homeUrl, termsOf, replaceTerms};
