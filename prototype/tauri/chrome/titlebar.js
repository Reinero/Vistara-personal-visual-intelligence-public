const invoke = action => window.__TAURI_INTERNALS__.invoke("caption_action", {action});
const drag = document.getElementById("drag");
const maximize = document.querySelector('[data-action="maximize"]');

document.querySelectorAll("button[data-action]").forEach(button => {
    button.addEventListener("click", () => invoke(button.dataset.action).catch(console.error));
});
drag.addEventListener("mousedown", event => {
    if (event.button === 0 && event.detail === 1) invoke("drag").catch(console.error);
});
drag.addEventListener("dblclick", () => invoke("maximize").catch(console.error));

window.setCaptionState = (theme, mode, maximized) => {
    document.documentElement.dataset.theme = theme;
    document.documentElement.dataset.mode = mode;
    maximize.dataset.maximized = maximized;
    const label = maximized ? "还原窗口" : "最大化";
    maximize.title = label;
    maximize.setAttribute("aria-label", label);
};
