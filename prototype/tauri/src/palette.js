(() => {
    // Title changes are one-way presentation hints. No window command is granted to this page.
    function update() {
        const {theme, mode} = document.body?.dataset || {};
        const palette = ["darkroom", "linear", "glass"].includes(theme) ? theme : "darkroom";
        document.title = "pvi-caption/" + palette + "/" + (mode === "light" ? mode : "dark")
            + "/" + (document.fullscreenElement ? "full" : "normal");
    }
    document.addEventListener("DOMContentLoaded", () => {
        new MutationObserver(update).observe(document.body, {attributes: true, attributeFilter: ["data-theme", "data-mode"]});
        document.addEventListener("fullscreenchange", update);
        update();
    }, {once: true});
})();
