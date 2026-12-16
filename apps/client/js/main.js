"use strict";

const config = require("./config.js");

if (config.environment == "development") {
    var ws = new WebSocket("ws://" + location.hostname + ":8081");
    ws.addEventListener("open", function (event) {
        console.log("Live-reloading websocket connected.");
    });
    ws.addEventListener("message", (event) => {
        console.log(event);
        if (event.data == "reload") {
            location.reload();
        }
    });
}

require("./util/polyfill.js");
const misc = require("./util/misc.js");
const views = require("./util/views.js");
const router = require("./router.js");

history.scrollRestoration = "manual";

router.exit(null, (ctx, next) => {
    ctx.state.scrollX = window.scrollX;
    ctx.state.scrollY = window.scrollY;
    // Chromium budgets replaceState and pushState together. A detail with
    // unchanged scroll coordinates has nothing to save on exit.
    const saved = history.state;
    if (router.url === ctx.canonicalPath && (!ctx.path.startsWith("/post/") ||
            !saved || saved.path !== ctx.canonicalPath ||
            (saved.scrollX || 0) !== window.scrollX || (saved.scrollY || 0) !== window.scrollY)) {
        ctx.replaceState();
    }
    if (misc.confirmPageExit()) {
        next();
    }
});

const mousetrap = require("mousetrap");
router.enter(null, (ctx, next) => {
    mousetrap.reset();
    next();
});

const api = require("./api.js");
const settings = require("./models/settings.js");

Promise.resolve()
    .then(() => api.fetchConfig())
    .then(
        () => {
            const controllers = [
                require("./controllers/post_main_controller.js"),
                require("./pvi_browse.js").register,
                require("./pvi_library.js").register,
                require("./controllers/not_found_controller.js"),
            ];
            for (let controller of controllers) {
                controller(router);
            }
        },
        (error) => {
            window.alert("Could not fetch basic configuration from server");
        }
    )
    .then(() => {
        if (settings.get().darkTheme) {
            document.body.classList.add("darktheme");
        }
    })
    .then(() => router.start());
