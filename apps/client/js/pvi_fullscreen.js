"use strict";

const PostList = require("./models/post_list.js");
const Post = require("./models/post.js");
const { originalSupported, neighbors, prepare, release, largeGif, animation } = require("./pvi_detail_preview.js");
const router = require("./router.js");
const { call } = require("./pvi_workstation.js");

function register() {
    let viewer = null;
    function open(id, anchor, params) {
        if (viewer || !id) return;
        const detailContext = router.ctx.path.startsWith("/post/") ? router.ctx : null;
        const dialog = document.createElement("dialog");
        dialog.className = "pvi-full-viewer";
        dialog.setAttribute("aria-label", "全屏原图");
        dialog.setAttribute("aria-keyshortcuts", "ArrowLeft ArrowRight Escape F11");
        dialog.tabIndex = -1;
        const status = document.createElement("span");
        status.setAttribute("role", "status");
        let image = new Image();
        image.alt = "原图";
        const bar = document.createElement("div");
        bar.className = "pvi-full-controls";
        bar.hidden = true;
        function setFeedback(message) {
            if (!message && bar.contains(document.activeElement))
                dialog.focus({ preventScroll: true });
            status.textContent = message;
            bar.hidden = !message;
        }
        let prevId,
            nextId,
            pendingImage,
            sequence = 0,
            ownsFullscreen = false;
        const scope = JSON.stringify([params.home,params.query,params.terms,params.source,params.mode,
            params.sort,params.snapshot,params.people]);
        const cache = new Map();
        const thumbnails = new Map();
        function smallFrame(asset) {
            let frame = thumbnails.get(asset);
            if (!frame) {
                frame = new Image();
                frame.src = "/media/" + encodeURIComponent(asset) + "/thumbnail";
                frame.decode().catch(() => {});
                thumbnails.set(asset, frame);
            }
            return frame;
        }
        function preview(asset, background = false) {
            const entry = prepare(asset, false, false, false, background);
            entry.ready = false;
            entry.promise.then(() => {entry.ready = true;}, () => {});
            return entry;
        }
        let activePreview, compositeRequest, loadingThumbnail, queuedSteps = 0;
        function discard(entry) {
            if (!entry) return;
            entry.abort.abort();
            entry.promise.then(img => { if (img !== image) release(img); }, () => {});
        }
        function move(direction) {
            const target = direction > 0 ? nextId : prevId;
            if (target) load(target);
            else if (navigating) queuedSteps += direction;
        }
        let navigating = false;
        let lastWheel = -Infinity;
        dialog.addEventListener("wheel", event => {
            if (event.ctrlKey || !event.deltaY || Math.abs(event.deltaX) > Math.abs(event.deltaY)) return;
            event.preventDefault();
            const now = performance.now();
            if (now - lastWheel < 180) return;
            lastWheel = now;
            move(Math.sign(event.deltaY));
        }, {passive:false});
        function control(label, fn) {
            const button = document.createElement("button");
            button.textContent = label;
            button.onclick = fn;
            bar.append(button);
            return button;
        }
        const previous = control("← 上一张", () => move(-1));
        const next = control("下一张 →", () => move(1));
        control("退出全屏", () => dialog.close());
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
                for (const frame of thumbnails.values()) frame.removeAttribute("src");
                thumbnails.clear();
                for (const entry of cache.values()) discard(entry);
                discard(activePreview);
                if (compositeRequest) compositeRequest.abort.abort();
                if (loadingThumbnail && loadingThumbnail !== image) loadingThumbnail.removeAttribute("src");
                release(image);
                document.removeEventListener("fullscreenchange", changed);
                if (pendingImage && pendingImage !== image) pendingImage.removeAttribute("src");
                image.removeAttribute("src");
                delete document.body.dataset.pviViewerFullscreen;
                if (ownsFullscreen && document.fullscreenElement)
                    document.exitFullscreen().catch(() => {});
                dialog.remove();
                viewer = null;
                if (detailContext && router.ctx === detailContext && image.dataset.assetId && image.dataset.assetId !== id) {
                    const {getPostUrl} = require("./util/views.js");
                    router.replace(getPostUrl(image.dataset.assetId, params), history.state, true);
                    return;
                }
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
            if (compositeRequest) compositeRequest.abort.abort();
            compositeRequest = null;
            if (pendingImage && pendingImage !== image) pendingImage.removeAttribute("src");
            pendingImage = null;
            discard(activePreview);
            if (loadingThumbnail && loadingThumbnail !== image) loadingThumbnail.removeAttribute("src");
            loadingThumbnail = null;
            let entry = cache.get(asset);
            if (entry) entry.background = false;
            cache.delete(asset);
            activePreview = entry;
            function paint(replacement) {
                if (ticket !== sequence || !dialog.open) return false;
                replacement.dataset.assetId = asset;
                image.replaceWith(replacement);
                release(image);
                image.removeAttribute("src");
                image = replacement;
                return true;
            }
            prevId = nextId = null;
            navigating = true;
            previous.disabled = next.disabled = false;
            neighbors(scope,asset,id => PostList.getAround(id,params,{noProgress:true})).then(around => {
                if (ticket !== sequence) return;
                navigating = false;
                prevId = around.prev && around.prev.id;
                nextId = around.next && around.next.id;
                previous.disabled = !prevId;
                next.disabled = !nextId;
                const keep = [nextId,prevId].filter(Boolean);
                for (const [id,frame] of thumbnails) {
                    if (!keep.includes(id) && id !== asset) {
                        if (frame !== image) frame.removeAttribute("src");
                        thumbnails.delete(id);
                    }
                }
                for (const id of keep) smallFrame(id);
                for (const [id, old] of cache) {
                    if (!keep.includes(id)) { cache.delete(id); discard(old); }
                }
                for (const id of keep) if (!cache.has(id)) {
                    const warm = preview(id, true);
                    cache.set(id,warm);
                    warm.promise.catch(() => { if (cache.get(id) === warm) cache.delete(id); });
                }
                if (queuedSteps) {
                    const step = Math.sign(queuedSteps);
                    queuedSteps -= step;
                    if (step > 0 ? nextId : prevId) move(step);
                    else queuedSteps = 0;
                }
            }).catch(() => {
                if (ticket === sequence) {
                    navigating = false; queuedSteps = 0;
                    previous.disabled = next.disabled = true;
                    setFeedback("相邻图片暂不可用");
                }
            });
            setFeedback("");
            let fitted = false;
            if (!entry || !entry.ready) {
                const low = smallFrame(asset);
                thumbnails.delete(asset);
                loadingThumbnail = low;
                low.decode().then(() => {
                    if (!fitted && image.dataset.assetId !== asset) paint(low);
                }).catch(() => {});
            }
            function showFit(task) { return task.promise.then(ready => {
                if (!fitted && paint(ready)) fitted = true;
                else release(ready);
            }); }
            let fit = entry && showFit(entry);
            if (fit) fit.catch(() => {});
            try {
                const post = await Post.get(asset, {noProgress:true});
                if (ticket !== sequence) return;
                const psd = post.assetFormat === "PSD";
                if (largeGif(post)) {
                    compositeRequest = animation(asset);
                    const animated = await compositeRequest.promise;
                    if (paint(animated)) fitted = true;
                    return;
                }
                if (!psd && !entry) {
                    activePreview = entry = preview(asset);
                    fit = showFit(entry);
                    fit.catch(() => {});
                }
                if (!psd && !originalSupported(post)) { await fit; return; }
                let high;
                if (psd) {
                    const current = document.querySelector('.post-view img[data-psd-composite-asset="' + CSS.escape(asset) + '"]');
                    if (current && current.complete && current.naturalWidth) {
                        high = current.cloneNode();
                        high.dataset.borrowedPreview = "true";
                        await high.decode();
                    } else {
                        compositeRequest = prepare(asset, false, true, true);
                        high = await compositeRequest.promise;
                    }
                } else {
                    high = new Image();
                    pendingImage = high;
                    high.src = "/media/"+encodeURIComponent(asset)+"/original";
                    await high.decode();
                }
                if (paint(high)) {
                    fitted = true;
                    high.alt = psd ? "PSD 高清原始合成" : "原图";
                } else release(high);
            } catch (error) {
                if (ticket === sequence) setFeedback("高清图暂不可用：" + error.message);
            }
        }
        viewer = { dialog, previous, next };
        // Fullscreen API disallows dialog elements; use the page as the fullscreen root.
        dialog.showModal();
        document.body.dataset.pviViewerFullscreen = "true";
        dialog.focus({ preventScroll: true });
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
        if (tile) {
            tile.dispatchEvent(new Event("pvi-fullscreen-select"));
            const home = tile.dataset.home;
            return [tile.dataset.assetId, tile, {home,source:home ? JSON.parse(home).source : undefined}];
        }
        const detail = document.querySelector(".post-view:not([inert]) [data-asset-id]");
        if (detail)
            return [
                detail.dataset.assetId,
                document.activeElement,
                router.ctx.parameters,
            ];
        return [];
    }
    document.addEventListener("contextmenu", (event) => {
        if (event.target.closest("input,textarea,select,[contenteditable]")) return;
        const transfer = require("./pvi_file_transfer.js");
        const destination = transfer.destination(event.target);
        const personTile = event.target.closest(".people-photo-tile");
        if (!destination && !personTile && !event.target.closest(".pvi-library-tile,.post-view .post-container")) return;
        event.preventDefault();
        const args = target(event.target);
        const asset = args[0] || (personTile && personTile.dataset.asset);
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
        if (asset) {
            add("复制", async () => { await transfer.pick(event.target, asset, "copy"); menu.close(); });
            add("剪切", async () => { await transfer.pick(event.target, asset, "cut"); menu.close(); });
        }
        if (destination) add("粘贴到 " + destination.name, async () => {
            await transfer.paste(destination);
            menu.close();
        });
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
        if (args[0]) {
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
        }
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
                if (event.repeat && !event.key.startsWith("Arrow")) return;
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
