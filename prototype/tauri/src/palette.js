(() => {
    // The library reports only appearance and whether its viewer needs the whole window.
    function update() {
        const {theme, mode} = document.body?.dataset || {};
        const palette = ["darkroom", "linear", "glass"].includes(theme) ? theme : "darkroom";
        document.title = "pvi-caption/" + palette + "/" + (mode === "light" ? mode : "dark")
            + "/" + (document.fullscreenElement || document.body?.dataset.pviViewerFullscreen === "true"
                ? "full" : "normal");
    }
    document.addEventListener("DOMContentLoaded", () => {
        new MutationObserver(update).observe(document.body, {attributes: true, attributeFilter: ["data-theme", "data-mode", "data-pvi-viewer-fullscreen"]});
        document.addEventListener("fullscreenchange", update);
        update();
    }, {once: true});
})();
