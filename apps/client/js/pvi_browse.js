"use strict";

const api = require("./api.js");
const router = require("./router.js");
const uri = require("./util/uri.js");
const topNavigation = require("./models/top_navigation.js");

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

function get(path, params, options) {
    return api.get(uri.formatApiLink(...path.split("/"), params), options);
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

// Detail-only presentation groups from the visual prototype. Published taxonomy stays intact.
const detailFacets = {
    char: new Set("1girl solo looking_at_viewer long_hair holding holding_weapon standing closed_mouth black_hair pointy_ears dark_elf purple_eyes elf upper_body expressionless".split(" ")),
    gear: new Set("weapon armor shoulder_armor pauldrons breastplate gauntlets sword dress shield gloves crown cape gold_trim black_armor tiara gem plate_armor warhammer_knight".split(" ")),
    env: new Set("outdoors sky cloud cloudy_sky fantasy dark_background dramatic_lighting night_sky castle mist epic_composition".split(" ")),
};

function renderDetailTags(host, rows, parameters) {
    const groups = {char:[], gear:[], env:[], artist:[], copyright:[], general:[], meta:[], rating:[], unknown:[]};
    const labels = {char:"角色与姿态", gear:"装备与服饰", env:"环境与氛围"};
    for (const row of rows) {
        const facet = Object.keys(detailFacets).find(key => detailFacets[key].has(row.raw_tag));
        const category = facet || (row.category === "character" ? "char" : row.category);
        (groups[category] || groups.unknown).push(row);
    }
    for (const [key, members] of Object.entries(groups)) {
        if (!members.length) continue;
        const title = labels[key] || categories[key] || "未分类";
        const group = element("section", "", {class:"vistara-tag-group", "data-facet":key});
        const heading = element("h3", title);
        heading.append(element("span", members.length));
        const list = element("ul", "", {"aria-label":title});
        for (const row of members) {
            const item = element("li", "", {"data-raw-tag":row.raw_tag});
            const tag = button("", () => applyTerm(parameters, {field:row.field, value:row.value}, "new"), "搜索 "+row.raw_tag);
            tag.title = [row.name, ...row.aliases, row.support].filter(Boolean).join(" · ");
            tag.append(element("span", row.raw_tag));
            if (row.count != null) tag.append(element("small", String(row.count)));
            item.append(tag);
            list.append(item);
        }
        group.append(heading, list);
        host.append(group);
    }
}

let detailCountLoad = Promise.resolve();

function detailTags(host, parameters, assetId, projection) {
    const panel = element("section", "", {class: "vistara-inspector-card vistara-detail-tags", "aria-label": "当前图片标签"});
    const heading = element("header");
    const title = element("h2", "标签");
    const count = element("span", "", {class:"vistara-detail-badge"});
    const copy = button("复制", copyTags, "复制标签");
    const {icon} = require("./vistara_shell.js");
    copy.prepend(icon("copy"));
    const label = element("div", "", {class:"vistara-detail-tag-title"});
    label.append(title, count);
    const model = select("标签来源", scopes, parameters.source || "any");
    const search = element("input", "", {type: "search", placeholder: "实时过滤当前图片标签…", "aria-label": "查找当前图标签", maxlength: "128"});
    const controls = element("div", "", {class: "vistara-detail-tag-controls"});
    const list = element("div", "", {class: "vistara-tag-results vistara-tag-pills"});
    const pills = button("胶囊", () => renderMode(true));
    const table = button("列表", () => renderMode(false));
    const status = element("small", "", {role: "status"});
    const more = button("继续加载标签", () => load(cursor));
    const sourceTools = element("div", "", {class:"vistara-detail-tag-source"});
    const sourceText = element("small");
    const other = button("其他来源", () => {
        model.wrapper.hidden = !model.wrapper.hidden;
        other.setAttribute("aria-expanded", String(!model.wrapper.hidden));
        if (!model.wrapper.hidden) model.input.focus();
    });
    other.setAttribute("aria-expanded", "false");
    other.prepend(icon("angle-right"));
    sourceTools.append(sourceText, other);
    model.wrapper.hidden = true;
    const switcher = element("div", "", {class:"vistara-tag-toggle", role:"group", "aria-label":"标签显示方式"});
    switcher.append(pills, table);
    controls.append(switcher, copy);
    heading.append(label, controls);
    const inputRow = element("label", "", {class:"vistara-detail-tag-search"});
    inputRow.append(icon("search"), search);
    let cursor, revision = 0, pending, composing = false, rows = [], busy = false;
    panel.append(heading, sourceTools, model.wrapper, inputRow, status, list, more);
    host.append(panel);
    function renderMode(value) {
        list.classList.toggle("vistara-tag-pills", value);
        pills.setAttribute("aria-pressed", String(value));
        table.setAttribute("aria-pressed", String(!value));
        sessionStorage.setItem("pvi-detail-tag-view", value ? "pills" : "list");
    }
    renderMode(sessionStorage.getItem("pvi-detail-tag-view") !== "list");
    function read(query, at, source, firstPaint, version) {
        return get("pvi/tag-index", {source, q:query, cursor:at, asset_id:assetId, projection:version || projection, first_paint:firstPaint || undefined});
    }
    async function load(at, fillVersion, validationRetry = 0) {
        if (at && busy) return;
        const attempt = ++revision;
        const source = model.input.value;
        sourceText.textContent = "数字为全库命中 · " + scopes[source];
        if (!at && !fillVersion) { rows = []; list.replaceChildren(); cursor = null; }
        busy = true;
        more.hidden = true;
        status.textContent = at || fillVersion ? "" : "正在读取标签…";
        try {
            const result = await read(search.value.trim(), at, source, !at && !fillVersion, fillVersion);
            if (!panel.isConnected || attempt !== revision) return;
            if (fillVersion) rows = [];
            if (result.counts_pending && result.items.length) {
                sourceText.textContent = scopes[source] + " · 全库命中数待加载";
                setTimeout(() => {
                    detailCountLoad = detailCountLoad.then(() => {
                        if (panel.isConnected && revision === attempt) return load(null, result.projection_version);
                    }).catch(() => {});
                }, 450);
            }
            count.textContent = result.asset_tag_count;
            rows.push(...result.items.map(row=>Object.assign({}, row, {
                support:row.source_ids.map(id=>modelNames[result.models[id]] || result.models[id] || id).join(" · "),
            })));
            list.replaceChildren();
            const target = Object.assign({}, parameters, {source});
            if (parameters.home) {
                target.home = JSON.stringify(Object.assign(JSON.parse(parameters.home), {source}));
            }
            renderDetailTags(list, rows, target);
            status.textContent = rows.length ? "" : "没有匹配的发布标签";
            cursor = result.next_cursor;
            more.hidden = !cursor;
        } catch (error) {
            if (attempt === revision) {
                status.textContent = error.message;
                more.hidden = !cursor;
                if (error.response && error.response.code === "TAG_PROJECTION_VALIDATING" && validationRetry < 8) {
                    setTimeout(() => {
                        if (panel.isConnected && revision === attempt) load(at, fillVersion, validationRetry + 1);
                    }, Math.min(4000, 250 * Math.pow(2, validationRetry)));
                }
            }
        } finally {
            if (attempt === revision) busy = false;
        }
    }
    const observer = new IntersectionObserver(entries => {
        if (cursor && entries.some(entry => entry.isIntersecting)) load(cursor);
    }, {root:host, rootMargin:"160px"});
    observer.observe(more);
    require("./util/views.js").monitorNodeRemoval(panel, () => observer.disconnect());
    async function copyTags() {
        copy.disabled = true;
        const source = model.input.value, names = new Set(), cursors = new Set();
        try {
            let at;
            do {
                const result = await read("", at, source);
                if (!panel.isConnected) return;
                for (const row of result.items) names.add(row.raw_tag);
                at = result.next_cursor;
                if (at && cursors.has(at)) throw new Error("标签分页已变化，请重试。");
                if (at) cursors.add(at);
            } while (at);
            if (!names.size) { status.textContent = "当前来源没有可复制的标签"; return; }
            await navigator.clipboard.writeText([...names].join(", "));
            status.textContent = "已复制 " + names.size + " 个标签";
        } catch (error) { status.textContent = error.message; }
        finally { copy.disabled = false; }
    }
    function schedule() {
        clearTimeout(pending);
        if (!composing) pending = setTimeout(() => { if (panel.isConnected) load(); }, 180);
    }
    search.addEventListener("input", schedule);
    search.addEventListener("compositionstart", () => { composing = true; clearTimeout(pending); });
    search.addEventListener("compositionend", () => { composing = false; schedule(); });
    model.input.addEventListener("change", () => { clearTimeout(pending); load(); });
    load();
    return panel;
}

function feedback(host, assetId) {
    const panel = element("section", "", {class: "vistara-detail-feedback vistara-inspector-card", "aria-label": "图片个人状态"});
    const actions = element("div", "", {class: "vistara-feedback-actions"});
    const status = element("small", "正在读取个人状态…", {role: "status"});
    let state = null;
    const stars = [1, 2, 3, 4, 5].map(value => button("☆", () => save({rating: value}), value + " 星"));
    const clear = button("清除", () => save({rating: null}), "清除评分");
    const inherit = button("恢复使用 digiKam 评分", () => save({inherit_rating: true}));
    inherit.hidden = true;
    const favorite = button("♡", () => save({favorite: !state.favorite}), "收藏图片");
    for (const star of stars) star.className = "vistara-rating-star";
    favorite.className = "vistara-rating-favorite";
    const rating = element("div", "", {class:"vistara-rating-stars", role:"group", "aria-label":"评分"});
    rating.append(...stars);
    actions.append(rating, clear, favorite);
    const heading = element("header");
    const score = element("span", "未评分", {class: "vistara-tag-count"});
    heading.append(element("h2", "评分与收藏"), score);
    panel.append(heading, actions, inherit, status, require("./vistara_mine.js").assignControl(assetId));
    host.append(panel);
    const controls = [...stars, favorite, clear, inherit];
    const path = "pvi/feedback/" + assetId;
    function render() {
        for (const control of controls) control.disabled = !state;
        if (!state) return;
        for (const [index, star] of stars.entries()) {
            star.textContent = "★";
            star.classList.toggle("is-rated", state.rating >= index + 1);
            star.setAttribute("aria-pressed", String(state.rating === index + 1));
        }
        clear.hidden = state.rating === null;
        clear.disabled = state.rating === null;
        inherit.hidden = !["pvi", "cleared"].includes(state.rating_origin) || !state.digikam_ratings.length;
        score.textContent = state.rating_origin === "conflict"
            ? "digiKam 评分不一致，选择星级确认"
            : state.rating ? state.rating + " / 5" + (state.rating_origin === "digikam" ? " · digiKam" : "") : "未评分";
        const label = state.favorite ? "取消收藏" : "收藏图片";
        favorite.textContent = state.favorite ? "♥ 1 喜欢" : "♡ 0 喜欢";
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

function postTags(host, parameters, assetId, navigation, metadata) {
    feedback(host, assetId);
    host.append(metadata);
    if (!parameters.snapshot || parameters.projection) {
        mountPostTags(host, parameters, assetId, parameters.projection);
        return;
    }
    navigation.then(around => {
        if (host.isConnected) mountPostTags(host, parameters, assetId, around && around.projection);
    });
}

function mountPostTags(host, parameters, assetId, projection) {
    const tagsPanel = detailTags(host, parameters, assetId, projection);
    const panel = element("details", "", {class: "pvi-provenance", "aria-label": "逐模型发布标签"});
    panel.append(element("summary", "模型来源与分数"));
    tagsPanel.append(panel);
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

    require("./vistara_shell.js").initialize();
    require("./pvi_tag_home.js").watchIngest();
    appRouter.enter(["setting"], () => require("./pvi_tag_home.js").setting());
    appRouter.enter(["system"], ctx => require("./vistara_logs.js").render(ctx));

}

module.exports = {installSearch, sidebar, postTags, register, element, button, select, get, scopes, homeUrl, termsOf, replaceTerms};
