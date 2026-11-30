"use strict";

const settings = require("./models/settings.js");
const router = require("./router.js");
const {element, button, homeUrl} = require("./pvi_browse.js");

const brand = "Vistara-pvi";
const themes = {darkroom: "暗房画廊", linear: "极客效率", glass: "通透琉璃"};
const sections = {
    folders: ["文件夹", "folder-o"], tags: ["标签", "tag"],
    mine: ["我的", "star-o"], people: ["人物", "users"],
};

function icon(name) {
    return element("i", "", {class: "fa fa-" + name, "aria-hidden": "true"});
}

function install() {
    const header = element("header", "", {class: "vistara-topbar"});
    const identity = element("a", brand, {class: "vistara-brand", href: "/"});
    identity.prepend(icon("picture-o"));
    const appearance = element("div", "", {
        id: "vistara-theme-options", class: "vistara-theme-options", popover: "auto",
        role: "group", "aria-label": "主题设置",
    });
    const trigger = element("button", "主题", {
        type: "button", popovertarget: appearance.id,
    });
    const paletteIcon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    paletteIcon.setAttribute("class", "vistara-theme-icon");
    paletteIcon.setAttribute("viewBox", "0 0 24 24");
    paletteIcon.setAttribute("aria-hidden", "true");
    paletteIcon.setAttribute("fill", "none");
    paletteIcon.setAttribute("stroke", "currentColor");
    paletteIcon.setAttribute("stroke-width", "1.8");
    paletteIcon.setAttribute("stroke-linecap", "round");
    const outline = document.createElementNS(paletteIcon.namespaceURI, "path");
    outline.setAttribute("d", "M12 3a9 9 0 1 0 0 18h1.3a1.5 1.5 0 0 0 1-2.6 1.8 1.8 0 0 1 1.2-3.1H18a3 3 0 0 0 3-3C21 7.2 17 3 12 3Z");
    const paintWells = document.createElementNS(paletteIcon.namespaceURI, "path");
    paintWells.setAttribute("d", "M7.5 12h.01M9.5 7.8h.01M14 7.5h.01M17.5 10.8h.01");
    paintWells.setAttribute("stroke-width", "2.8");
    paletteIcon.append(outline, paintWells);
    trigger.prepend(paletteIcon);
    const modes = element("div", "", {class: "vistara-theme-modes", role: "group", "aria-label": "显示模式"});
    const darkMode = themeOption("深色", {darkTheme: true});
    const lightMode = themeOption("浅色", {darkTheme: false});
    darkMode.prepend(icon("moon-o"));
    lightMode.prepend(icon("sun-o"));
    modes.append(darkMode, lightMode);
    const palette = element("div", "", {class: "vistara-palettes", role: "group", "aria-label": "视觉主题"});
    let preference = settings.get().vistaraTheme;
    let dark = preference ? settings.get().darkTheme : true;
    let managementPage = false;

    function themeOption(label, change) {
        const control = button(label, () => {
            save(change);
            appearance.hidePopover();
            trigger.focus({preventScroll: true});
        });
        const check = icon("check");
        check.classList.add("vistara-theme-check");
        control.append(check);
        return control;
    }

    function save(change) {
        settings.save(Object.assign({
            vistaraTheme: document.body.dataset.theme, darkTheme: document.body.dataset.mode === "dark",
        }, change));
        preference = settings.get().vistaraTheme;
        dark = settings.get().darkTheme;
        paint();
    }
    function paint() {
        dark = Boolean(dark);
        const fallback = managementPage ? "glass" : "darkroom";
        const activeDark = preference ? dark : !managementPage;
        document.body.dataset.theme = Object.hasOwn(themes, preference) ? preference : fallback;
        document.body.dataset.mode = activeDark ? "dark" : "light";
        document.body.classList.toggle("darktheme", activeDark);
        for (const item of palette.children) {
            item.setAttribute("aria-pressed", String(item.dataset.palette === document.body.dataset.theme));
        }
        darkMode.setAttribute("aria-pressed", String(activeDark));
        lightMode.setAttribute("aria-pressed", String(!activeDark));
    }
    for (const [key, label] of Object.entries(themes)) {
        const control = themeOption(label, {vistaraTheme: key});
        control.dataset.palette = key;
        palette.append(control);
    }
    appearance.append(modes, palette);
    header.append(identity, trigger, appearance);
    const rail = element("nav", "", {class: "pvi-library-rail vistara-rail", "aria-label": "主导航"});
    const gallery = element("div");
    let currentHome = {};
    for (const [key, [label, symbol]] of Object.entries(sections)) {
        const control = button(label, () => {
            if (location.pathname === "/" && currentHome.tab === key) {
                const expand = document.querySelector(".vistara-panel-toggle");
                const toggle = expand && expand.hidden ? document.querySelector(".vistara-sidebar-header button") : expand;
                if (toggle) toggle.click();
                return;
            }
            router.show(homeUrl(Object.assign({}, currentHome, {tab: key, offset: 0, browse_version: null})));
        });
        control.dataset.section = key;
        control.prepend(icon(symbol));
        gallery.append(control);
    }
    const management = element("div");
    for (const [key, label, symbol, path] of [
        ["setting", "合集", "database", "/setting"], ["system", "日志", "terminal", "/system"],
    ]) {
        const link = element("a", label, {href: path, "data-section": key, title: label});
        link.prepend(icon(symbol));
        management.append(link);
    }
    const power = button("", shutDown, "关闭 " + brand + " 服务");
    power.className = "vistara-service";
    power.append(element("span", "", {"aria-hidden": "true"}));
    management.append(power);
    rail.append(gallery, management);
    document.body.prepend(header, rail);
    paint();
    document.addEventListener("keydown", event => {
        if (!(event.ctrlKey || event.metaKey) || event.key.toLowerCase() !== "k") return;
        const search = document.querySelector(".pvi-home-entry input");
        if (!search || document.querySelector("dialog[open]")) return;
        event.preventDefault();
        search.focus();
    });

    async function shutDown() {
        if (!window.confirm("关闭 " + brand + " 服务和后台工作进程？所有标签页都会断开，进行中的任务可能中断。")) return;
        power.disabled = true;
        try {
            const reply = await fetch("/api/pvi/shutdown", {method: "POST", headers: {"X-PVI-Action": "shutdown"}});
            if (reply.status !== 202) throw new Error([404, 405].includes(reply.status)
                ? "请重新打开 " + brand + " 以更新后台。" : "服务未接受关闭请求。");
            const message = element("p", "正在关闭 " + brand + " 服务和后台任务…", {role: "status"});
            document.getElementById("content-holder").replaceChildren(message);
            header.remove();
            rail.remove();
            for (let i = 0; i < 55; i++) {
                await new Promise(resolve => setTimeout(resolve, 1000));
                try { await fetch("/api/info", {cache: "no-store"}); }
                catch (_) { message.textContent = brand + " 服务已断开。可以关闭此页，或重新打开启动器。"; return; }
            }
            message.textContent = "已提交关闭请求，尚未确认服务断开。";
        } catch (error) { window.alert(error.message); power.disabled = false; }
    }

    return (section, home) => {
        if (home) currentHome = home;
        managementPage = section === "setting" || section === "system";
        if (managementPage) document.body.dataset.managementPage = section;
        else delete document.body.dataset.managementPage;
        paint();
        for (const item of rail.querySelectorAll("[data-section]")) {
            item.setAttribute("aria-current", item.dataset.section === section ? "page" : "false");
        }
    };
}

let activate;
exports.initialize = () => { activate = install(); };
exports.activate = (section, home) => activate(section, home);
exports.sections = sections;
exports.icon = icon;
