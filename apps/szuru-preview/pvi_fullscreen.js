"use strict";

const PostList = require("./models/post_list.js");
const Post = require("./models/post.js");
const { originalSupported, psdCompositeUrl } = require("./pvi_detail_preview.js");
const router = require("./router.js");
const { call } = require("./pvi_workstation.js");

function register() {
    let viewer = null;
    function open(id, anchor, params) {
        if (viewer || !id) return;
        const dialog = document.createElement("dialog");
        dialog.className = "pvi-full-viewer";
        dialog.setAttribute("aria-label", "全屏原图");
        const status = document.createElement("span");
        status.setAttribute("role", "status");
        let image = new Image();
        image.alt = "原图";
        const bar = document.createElement("div");
        bar.className = "pvi-full-controls";
        let prevId,
            nextId,
            pendingImage,
            sequence = 0,
            ownsFullscreen = false;
        function control(label, fn) {
            const button = document.createElement("button");
            button.textContent = label;
            button.onclick = fn;
            bar.append(button);
            return button;
        }
        const previous = control("← 上一张", () => load(prevId));
        const next = control("下一张 →", () => load(nextId));
        const close = control("退出全屏", () => dialog.close());
        bar.append(status);
        dialog.append(image, bar);
        document.body.append(dialog);
        function changed() {
            if (!document.fullscreenElement && dialog.open) dialog.close();
        }
        dialog.addEventListener(
            "close",
            () => {
                sequence++;
                document.removeEventListener("fullscreenchange", changed);
                if (pendingImage) pendingImage.removeAttribute("src");
                image.removeAttribute("src");
                delete document.body.dataset.pviViewerFullscreen;
                if (ownsFullscreen && document.fullscreenElement)
                    document.exitFullscreen().catch(() => {});
                dialog.remove();
                viewer = null;
                const latest =
                    image.dataset.assetId &&
                    document.querySelector(
                        '.pvi-library-tile[data-asset-id="' +
                            CSS.escape(image.dataset.assetId) +
                            '"]',
                    );
                if (latest) {
                    for (const old of document.querySelectorAll(
                        ".pvi-library-tile[data-current]",
                    )) {
                        delete old.dataset.current;
                        old.removeAttribute("aria-current");
                    }
                    latest.dataset.current = "true";
                    latest.setAttribute("aria-current", "true");
                    latest.focus({ preventScroll: true });
                } else if (anchor && anchor.isConnected)
                    anchor.focus({ preventScroll: true });
            },
            { once: true },
        );
        async function load(asset) {
            if (!asset) return;
            const ticket = ++sequence;
            if (pendingImage) pendingImage.removeAttribute("src");
            pendingImage = null;
            previous.disabled = next.disabled = true;
            status.textContent = "正在读取原图…";
            try {
                const adjacent = PostList.getAround(asset, params, {noProgress: true}).catch(() => null);
                const post = await Post.get(asset, {noProgress: true});
                if (ticket !== sequence) return;
                const original = originalSupported(post);
                const replacement = new Image();
                pendingImage = replacement;
                const psd = post.assetFormat === "PSD";
                const regular = "/media/" + encodeURIComponent(asset) + (original ? "/original" : "/detail");
                replacement.alt = psd ? "PSD 原始合成" : original ? "原图" : "适屏预览";
                replacement.src = psd ? psdCompositeUrl(asset) : regular;
                let high = psd;
                try {
                    await replacement.decode();
                } catch (error) {
                    if (!psd || ticket !== sequence) throw error;
                    high = false;
                    replacement.src = regular;
                    await replacement.decode();
                }
                if (ticket !== sequence) return;
                replacement.dataset.assetId = asset;
                image.replaceWith(replacement);
                image.removeAttribute("src");
                image = replacement;
                status.textContent = high ? "PSD 高清原始合成" : original ? "" : "正在全屏显示适屏预览";
                const around = await adjacent;
                if (ticket !== sequence) return;
                prevId = around && around.prev && around.prev.id;
                nextId = around && around.next && around.next.id;
            } catch (error) {
                if (ticket === sequence)
                    status.textContent = "无法显示此原图：" + error.message;
            } finally {
                if (ticket === sequence) {
                    if (pendingImage && pendingImage !== image) pendingImage.removeAttribute("src");
                    pendingImage = null;
                    previous.disabled = !prevId;
                    next.disabled = !nextId;
                }
            }
        }
        viewer = { dialog, previous, next };
        // Fullscreen API disallows dialog elements; use the page as the fullscreen root.
        dialog.showModal();
        document.body.dataset.pviViewerFullscreen = "true";
        close.focus();
        if (
            !document.fullscreenElement &&
            document.documentElement.requestFullscreen
        ) {
            document.documentElement
                .requestFullscreen()
                .then(() => {
                    ownsFullscreen = true;
                    if (dialog.open)
                        document.addEventListener("fullscreenchange", changed);
                    else if (document.fullscreenElement)
                        document.exitFullscreen().catch(() => {});
                })
                .catch(() => {}); // The viewport-filling dialog remains usable.
        }
        load(id);
    }
    function target(node) {
        const tile = node && node.closest(".pvi-library-tile");
        if (tile)
            return [tile.dataset.assetId, tile, { home: tile.dataset.home }];
        const detail = document.querySelector(".post-view [data-asset-id]");
        if (detail)
            return [
                detail.dataset.assetId,
                document.activeElement,
                router.ctx.parameters,
            ];
        return [];
    }
    document.addEventListener("contextmenu", (event) => {
        if (
            !event.target.closest(
                ".pvi-library-tile, .post-view .post-container",
            )
        )
            return;
        event.preventDefault();
        const args = target(event.target);
        const menu = document.createElement("dialog");
        menu.className = "pvi-file-menu";
        menu.setAttribute("aria-label", "图片操作");
        const status = document.createElement("small");
        const add = (text, fn) => {
            const btn = document.createElement("button");
            btn.textContent = text;
            btn.onclick = async () => {
                btn.disabled = true;
                try {
                    await fn();
                } catch (e) {
                    status.textContent = e.message;
                } finally {
                    btn.disabled = false;
                }
            };
            menu.append(btn);
        };
        async function choose(rename) {
            const { files } = await call("files", args[0]);
            if (!files.length) throw new Error("没有可用的已登记文件。");
            menu.replaceChildren();
            const paths = document.createElement("select");
            paths.setAttribute("aria-label", "选择原文件");
            files.forEach((f, i) => paths.add(new Option(f.path, String(i))));
            menu.append(paths);
            const name = document.createElement("input");
            name.setAttribute("aria-label", "新文件名");
            const update = () => {
                name.value = files[paths.selectedIndex].path
                    .split(/[\\/]/)
                    .pop();
            };
            paths.onchange = update;
            update();
            if (rename) menu.append(name);
            async function perform() {
                const f = files[paths.selectedIndex];
                if (rename) {
                    await call("rename", args[0], {
                        file_id: f.file_id,
                        revision: f.revision,
                        identity: f.identity,
                        name: name.value,
                    });
                    menu.close();
                    location.reload();
                } else {
                    await call("reveal", args[0], { file_id: f.file_id });
                    menu.close();
                }
            }
            if (!rename && files.length === 1) {
                menu.append(status);
                await perform();
                return;
            }
            add(rename ? "确认重命名" : "打开文件管理器", perform);
            add("取消", () => menu.close());
            menu.append(status);
            if (rename) {
                name.focus();
                name.select();
            }
        }
        const link = event.target.closest("a.pvi-library-tile");
        if (link) add("打开图片", () => {
            menu.close();
            link.click();
        });
        const details = event.target.closest(".post-view");
        if (args[0] && ((link && (link.dataset.format === "PSD" || /\.psd$/i.test(link.getAttribute("aria-label"))))
                || (details && details.dataset.psd === "true"))) {
            add("PSD 交互式预览", () => {
                menu.close();
                require("./pvi_psd_preview.js").open(args[0], link || args[1]);
            });
        }
        add("全屏查看原图", () => {
            menu.close();
            open(...args);
        });
        add("重命名", () => choose(true));
        add("从文件管理器打开", () => choose(false));
        add("删除图片文件", () => {
            menu.close();
            require("./pvi_file_delete.js").confirmDelete(args[0], document.activeElement);
        });
        add("取消", () => menu.close());
        menu.append(status);
        function outside(event) {
            const rect = menu.getBoundingClientRect();
            return event.target === menu && (event.clientX < rect.left || event.clientX >= rect.right
                || event.clientY < rect.top || event.clientY >= rect.bottom);
        }
        let startedOutside = false;
        menu.addEventListener("pointerdown", event => {
            startedOutside = event.button === 0 && outside(event);
        });
        menu.addEventListener("click", event => {
            if (startedOutside && outside(event)) menu.close();
            startedOutside = false;
        });
        menu.addEventListener("close", () => menu.remove(), { once: true });
        document.body.append(menu);
        menu.showModal();
        menu.style.left =
            Math.max(
                0,
                Math.min(event.clientX, innerWidth - menu.offsetWidth),
            ) + "px";
        menu.style.top =
            Math.max(
                0,
                Math.min(event.clientY, innerHeight - menu.offsetHeight),
            ) + "px";
    });
    document.addEventListener(
        "keydown",
        (event) => {
            if (viewer) {
                if (
                    !["Escape", "F11", "ArrowLeft", "ArrowRight"].includes(
                        event.key,
                    )
                )
                    return;
                event.preventDefault();
                event.stopImmediatePropagation();
                if (event.repeat) return;
                if (event.key === "ArrowLeft") viewer.previous.click();
                else if (event.key === "ArrowRight") viewer.next.click();
                else viewer.dialog.close();
            } else if (event.key === "F11" && !document.querySelector(".pvi-psd-dialog[open]")) {
                const node =
                    document.querySelector(".pvi-library-tile:hover") ||
                    document.activeElement.closest(".pvi-library-tile") ||
                    document.querySelector(".pvi-library-tile[data-current]") ||
                    document.querySelector(".pvi-library-tile");
                const [id, anchor, params] = target(node);
                if (id) {
                    event.preventDefault();
                    if (!event.repeat) open(id, anchor, params);
                }
            }
        },
        true,
    );
}
module.exports = { register };
