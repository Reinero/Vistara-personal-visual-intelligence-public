"use strict";

const {element, button, select} = require("./pvi_browse.js");
const {call} = require("./pvi_workstation.js");
const nav = require("./models/top_navigation.js");
const {activate} = require("./vistara_shell.js");

function systemLogs() {
    const panel = element("section", "", {"aria-label": "System"});
    const list = element("ol", "", {"class": "pvi-system-log-list"});
    const status = element("p", "", {role: "status"});
    const module = select("模块", {all: "全部模块", library: "图库与入库", tags: "标签与模型",
        people: "人物", assets: "图像与组织", albums: "相册", evaluation: "评测", system: "系统与其他"}, "all");
    const levels = {INFO: "一般", WARNING: "警告", ERROR: "错误"};
    const level = select("等级", Object.assign({all: "全部"}, levels), "all");
    const phrase = element("input", "", {type: "search", placeholder: "搜索日志关键词", "aria-label": "日志关键词", maxlength: "120"});
    let cursor = null;
    let generation = 0;
    const next = button("加载更早的日志", () => load(true));
    next.hidden = true;
    const refresh = button("刷新", () => load());
    const filters = element("form", "", {"class": "pvi-system-log-filters"});

    function render(row) {
        const item = element("li", "", {"data-level": row.level});
        const date = new Date(row.at);
        const selectedModule = Array.from(module.input.options).find(option => option.value === row.module);
        item.append(element("time", Number.isNaN(date.getTime()) ? row.at : date.toLocaleString(), {datetime: row.at}),
            element("span", levels[row.level], {"class": "pvi-system-level"}),
            element("span", selectedModule ? selectedModule.textContent : row.module),
            element("strong", row.title));
        for (const error of row.errors) {
            item.append(element("p", (error.count ? error.count + " 项 · " : "") + error.message + " · " + error.code));
        }
        if (row.id) {
            const details = element("details");
            details.append(element("summary", "记录详情"), element("code", row.action + " · " + row.id));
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
    filters.append(module.wrapper, level.wrapper, phrase, refresh);
    panel.append(filters, status, list, next);
    return {panel, open(filter = "all", severity = "all") {
        module.input.value = filter;
        if (!module.input.value) module.input.value = "all";
        level.input.value = severity;
        if (!level.input.value) level.input.value = "all";
        load();
    }};
}
function render(ctx) {
    activate("system");
    nav.setTitle("系统日志");
    const view = systemLogs();
    const page = element("main", "", {class: "pvi-collections vistara-management vistara-logs"});
    const header = element("header");
    header.append(element("h1", "系统日志"), element("p", "查看入库、标签和其他后台任务的运行记录。"));
    page.append(header, view.panel);
    document.getElementById("content-holder").replaceChildren(page);
    const query = new URLSearchParams(ctx.path.split("?")[1]);
    view.open(query.get("module") || "all", query.get("level") || "all");
}

module.exports = {render};
