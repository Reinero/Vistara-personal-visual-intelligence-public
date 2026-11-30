"use strict";

const {element, button, select} = require("./pvi_browse.js");
const {call} = require("./pvi_workstation.js");
const {monitorNodeRemoval} = require("./util/views.js");
const nav = require("./models/top_navigation.js");
const {activate} = require("./vistara_shell.js");

const modules = {library: "图库与入库", tags: "标签与模型", people: "人物",
    assets: "图像与组织", albums: "相册", evaluation: "评测", system: "系统与其他"};
const levels = {INFO: "一般", WARNING: "警告", ERROR: "错误"};
const number = new Intl.NumberFormat("zh-CN");

function localTime(value) {
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

function metrics(row) {
    const result = element("div", "", {class: "pvi-system-metrics"});
    if (row.progress) {
        const {done, total, unit} = row.progress;
        const label = "已处理 " + number.format(done) + (total ? " / " + number.format(total) : "") + " " + unit;
        if (total && row.state === "RUNNING") {
            result.append(element("progress", "", {value: String(done), max: String(total), "aria-label": label}));
        }
        result.append(element("span", label));
    }
    for (const count of row.counts || []) {
        result.append(element("span", count.label + " " + number.format(count.value)));
    }
    return result;
}

function currentActivity(openHistory) {
    const section = element("section", "", {class: "pvi-system-activity", "aria-labelledby": "pvi-activity-heading"});
    const header = element("header", "", {class: "pvi-system-activity-header"});
    const heading = element("h2", "后台任务", {id: "pvi-activity-heading"});
    const summary = element("p", "正在读取后台任务…", {role: "status"});
    const published = element("p", "", {class: "pvi-system-published"});
    const items = element("ul", "", {class: "pvi-system-active-list"});
    const overflow = element("p");
    const refresh = button("刷新任务", () => load());
    let timer, loading = false, signature = null;
    header.append(heading, refresh);
    section.append(header, summary, published, items, overflow);

    function task(row) {
        const entry = element("li", "", {"data-state": row.state});
        const title = element("div", "", {class: "pvi-system-task-title"});
        title.append(element("h3", row.title), element("span", row.status, {class: "pvi-system-task-state"}));
        entry.append(title);
        if (row.collection) entry.append(element("p", row.collection, {class: "pvi-system-collection"}));
        if (row.phase) entry.append(element("p", row.phase));
        const numbers = metrics(row);
        if (numbers.childElementCount) entry.append(numbers);
        if (row.outcome) entry.append(element("p", row.outcome, {class: "pvi-system-task-note"}));
        const bottom = element("div", "", {class: "pvi-system-task-bottom"});
        bottom.append(element("time", "更新于 " + localTime(row.updated_at), {datetime: row.updated_at}),
            button("查看任务日志", () => openHistory(row.id), "查看任务日志 " + row.title));
        entry.append(bottom);
        return entry;
    }

    function render(data) {
        const running = data.totals.RUNNING || 0, waiting = data.totals.QUEUED || 0, paused = data.totals.PAUSED || 0;
        const total = running + waiting + paused;
        summary.textContent = total ? [
            running && number.format(running) + " 项运行中",
            waiting && number.format(waiting) + " 项排队",
            paused && number.format(paused) + " 项暂停",
            !data.worker_online && "后台执行器未就绪",
        ].filter(Boolean).join(" · ") :
            data.worker_online ? "当前没有后台任务。" : "当前没有排队任务，后台执行器未就绪。";
        const stamp = data.tag_index.published_at;
        published.textContent = stamp ? "标签搜索正在使用 " + localTime(stamp) + " 发布的索引。"
            : "暂无已发布的标签搜索索引。";
        const nextSignature = JSON.stringify(data.items);
        if (nextSignature !== signature && !items.contains(document.activeElement)) {
            items.replaceChildren(...data.items.map(task));
            signature = nextSignature;
        }
        overflow.textContent = data.items.length < total ? "显示 " + data.items.length + " 项后台任务。" : "";
    }

    async function load() {
        if (!section.isConnected || document.hidden || loading) return;
        clearTimeout(timer);
        loading = true;
        refresh.disabled = true;
        try {
            const data = await call("system_activity");
            if (section.isConnected) render(data);
        } catch (error) {
            if (section.isConnected) summary.textContent = "暂时无法更新后台任务。可点击「刷新任务」重试。";
        } finally {
            loading = false;
            refresh.disabled = false;
            if (section.isConnected && !document.hidden) timer = setTimeout(load, 3500);
        }
    }

    function visibility() {
        if (document.hidden) clearTimeout(timer);
        else load();
    }
    document.addEventListener("visibilitychange", visibility);
    monitorNodeRemoval(section, () => {
        clearTimeout(timer);
        document.removeEventListener("visibilitychange", visibility);
    });
    return {section, load};
}

function systemLogs() {
    const panel = element("section", "", {"aria-labelledby": "pvi-history-heading"});
    const list = element("ol", "", {class: "pvi-system-log-list"});
    const status = element("p", "", {role: "status"});
    const module = select("模块", Object.assign({all: "全部模块"}, modules), "all");
    const level = select("等级", Object.assign({all: "全部"}, levels), "all");
    const phrase = element("input", "", {type: "search", placeholder: "搜索任务、状态或任务 ID",
        "aria-label": "日志关键词", maxlength: "120"});
    let cursor = null, generation = 0;
    const next = button("加载更早的日志", () => load(true));
    next.hidden = true;
    const refresh = button("刷新记录", () => load());
    const filters = element("form", "", {class: "pvi-system-log-filters"});

    function render(row) {
        const item = element("li", "", {"data-level": row.level});
        const heading = element("div", "", {class: "pvi-system-log-title"});
        heading.append(element("strong", row.title), element("span", levels[row.level], {class: "pvi-system-level"}));
        item.append(heading, element("time", localTime(row.at), {datetime: row.at}),
            element("span", modules[row.module] || row.module));
        if (row.collection) item.append(element("span", row.collection));
        const numbers = metrics(row);
        if (numbers.childElementCount) item.append(numbers);
        if (row.outcome) item.append(element("p", row.outcome));
        for (const error of row.errors) {
            item.append(element("p", (error.count ? number.format(error.count) + " 项 · " : "") + error.message));
        }
        if (row.id) {
            const details = element("details");
            details.append(element("summary", "技术详情"), element("code", row.action + " · " + row.id));
            for (const error of row.errors) details.append(element("div", error.code));
            item.append(details);
        }
        return item;
    }

    async function load(append = false) {
        const revision = ++generation;
        next.disabled = true;
        status.textContent = "正在读取日志…";
        try {
            const query = {module: module.input.value, level: level.input.value, q: phrase.value.trim()};
            if (append && cursor) query.before = cursor;
            const data = await call("system_logs", null, {}, query);
            if (!panel.isConnected || revision !== generation) return;
            if (!append) list.replaceChildren();
            list.append(...data.items.map(render));
            cursor = data.next;
            status.textContent = list.childElementCount ? "" : "此筛选条件下没有日志。";
            next.hidden = !cursor;
        } catch (error) {
            if (revision === generation) status.textContent = error.message;
        } finally {
            if (revision === generation) next.disabled = false;
        }
    }

    module.input.onchange = level.input.onchange = () => load();
    filters.addEventListener("submit", event => {event.preventDefault(); load();});
    filters.append(module.wrapper, level.wrapper, phrase, element("button", "搜索", {type: "submit"}), refresh);
    panel.append(element("h2", "运行记录", {id: "pvi-history-heading"}), filters, status, list, next);
    return {
        panel,
        open(filter = "all", severity = "all", keyword = "") {
            module.input.value = filter;
            if (!module.input.value) module.input.value = "all";
            level.input.value = severity;
            if (!level.input.value) level.input.value = "all";
            phrase.value = keyword;
            load();
        },
        forTask(id) {
            this.open("all", "all", id);
            phrase.focus();
        },
    };
}

function render(ctx) {
    activate("system");
    nav.setTitle("系统日志");
    const history = systemLogs();
    const activity = currentActivity(id => history.forTask(id));
    const page = element("main", "", {class: "pvi-collections vistara-management vistara-logs"});
    page.append(element("h1", "系统日志"), activity.section, history.panel);
    document.getElementById("content-holder").replaceChildren(page);
    const query = new URLSearchParams(ctx.path.split("?")[1]);
    activity.load();
    history.open(query.get("module") || "all", query.get("level") || "all", query.get("q") || "");
}

module.exports = {render};
