"use strict";

const settings = require("../models/settings.js");
const views = require("../util/views.js");
const optimizedResize = require("../util/optimized_resize.js");
const preview = require("../pvi_detail_preview.js");

class PostContentControl {
    constructor(hostNode, post, viewportSizeCalculator, fitFunctionOverride, loadedImage) {
        this._loadedImage = loadedImage;
        this._post = post;
        this._viewportSizeCalculator = viewportSizeCalculator;
        this._hostNode = hostNode;
        this._template = views.getTemplate("post-content");

        let fitMode = settings.get().fitMode;
        if (typeof fitFunctionOverride !== "undefined") {
            fitMode = fitFunctionOverride;
        }

        this._currentFitFunction =
            {
                "fit-both": this.fitBoth,
                "fit-original": this.fitOriginal,
                "fit-width": this.fitWidth,
                "fit-height": this.fitHeight,
            }[fitMode] || this.fitBoth;

        this._install();

        this._post.addEventListener("changeContent", (e) =>
            this._evtPostContentChange(e)
        );
    }

    disableOverlay() {
        this._hostNode.querySelector(".post-overlay").style.display = "none";
    }

    fitWidth() {
        this._currentFitFunction = this.fitWidth;
        const mul = this._post.canvasHeight / this._post.canvasWidth;
        let width = this._viewportWidth;
        if (!settings.get().upscaleSmallPosts) {
            width = Math.min(this._post.canvasWidth, width);
        }
        this._resize(width, width * mul);
    }

    fitHeight() {
        this._currentFitFunction = this.fitHeight;
        const mul = this._post.canvasWidth / this._post.canvasHeight;
        let height = this._viewportHeight;
        if (!settings.get().upscaleSmallPosts) {
            height = Math.min(this._post.canvasHeight, height);
        }
        this._resize(height * mul, height);
    }

    fitBoth() {
        this._currentFitFunction = this.fitBoth;
        let mul = this._post.canvasHeight / this._post.canvasWidth;
        if (this._viewportWidth * mul < this._viewportHeight) {
            let width = this._viewportWidth;
            if (!settings.get().upscaleSmallPosts) {
                width = Math.min(this._post.canvasWidth, width);
            }
            this._resize(width, width * mul);
        } else {
            let height = this._viewportHeight;
            if (!settings.get().upscaleSmallPosts) {
                height = Math.min(this._post.canvasHeight, height);
            }
            this._resize(height / mul, height);
        }
    }

    replacePrepared(displayed, image) {
        if (!displayed.isConnected) {
            preview.release(image);
            return;
        }
        image.className = "resize-listener";
        displayed.replaceWith(image);
        views.monitorNodeRemoval(image, () => preview.release(image));
        this._refreshSize();
    }

    fitOriginal() {
        if (!preview.originalSupported(this._post)) {
            const message = this._hostNode.closest(".post-view").querySelector(".pvi-image-error");
            message.textContent = "这张图片使用适屏预览。可在系统文件管理器中打开原文件。";
            message.hidden = false;
            this.fitBoth();
            return;
        }
        this._currentFitFunction = this.fitOriginal;
        this._resize(this._post.canvasWidth, this._post.canvasHeight);
        const displayed = this._postContentNode.querySelector("img[data-pvi-ready-at]");
        if (!displayed || displayed.dataset.pviOriginal || this._originalTask) return;
        this._originalTask = preview.prepare(this._post.id, true);
        this._originalTask.promise.then(image => {
            if (!displayed.isConnected || this._currentFitFunction !== this.fitOriginal) {
                preview.release(image);
                return;
            }
            image.className = "resize-listener";
            displayed.replaceWith(image);
            views.monitorNodeRemoval(image, () => preview.release(image));
            this._resize(this._post.canvasWidth, this._post.canvasHeight);
        }).catch(() => {
            const view = this._hostNode.closest(".post-view");
            const message = view && view.querySelector(".pvi-image-error");
            if (message) {
                message.hidden = false;
                message.textContent = "原图暂不可读，当前仍显示详情预览。";
            }
        }).finally(() => { this._originalTask = null; });
    }

    get _viewportWidth() {
        return this._viewportSizeCalculator()[0];
    }

    get _viewportHeight() {
        return this._viewportSizeCalculator()[1];
    }

    _evtPostContentChange(e) {
        this._post = e.detail.post;
        this._post.mutateContentUrl();
        this._reinstall();
    }

    _resize(width, height) {
        const resizeListenerNodes = [this._postContentNode].concat(
            ...this._postContentNode.querySelectorAll(".resize-listener")
        );
        for (let node of resizeListenerNodes) {
            node.style.width = width + "px";
            node.style.height = height + "px";
        }
    }

    _refreshSize() {
        if (window.innerWidth <= 800) {
            const buttons = document.querySelector(".sidebar > .buttons");
            if (buttons) {
                const content = document.querySelector(".content");
                content.insertBefore(buttons, content.querySelector(".post-container + *"));

                const afterControls = document.querySelector(".content > .after-mobile-controls");
                if (afterControls) {
                    afterControls.parentElement.parentElement.appendChild(afterControls);
                }
            }
        } else {
            const buttons = document.querySelector(".content > .buttons");
            if (buttons) {
                const sidebar = document.querySelector(".sidebar");
                sidebar.insertBefore(buttons, sidebar.firstElementChild);
            }

            const afterControls = document.querySelector(".content + .after-mobile-controls");
            if (afterControls) {
                document.querySelector(".content").appendChild(afterControls);
            }
        }

        this._currentFitFunction();
    }

    _install() {
        this._reinstall();
        this._onResize = () => this._refreshSize();
        optimizedResize.add(this._onResize);
        views.monitorNodeRemoval(this._hostNode, () => {
            this._uninstall();
        });
    }

    _reinstall() {
        const newNode = this._template({
            post: this._post,
            loadedImage: this._loadedImage,
            autoplay: settings.get().autoplayVideos,
        });
        if (this._loadedImage) {
            const image = this._loadedImage;
            image.className = "resize-listener";
            newNode.querySelector("img").replaceWith(image);
            views.monitorNodeRemoval(image, () => preview.release(image));
            this._loadedImage = null;
        }
        if (settings.get().transparencyGrid) {
            newNode.classList.add("transparency-grid");
        }
        if (this._postContentNode) {
            this._hostNode.replaceChild(newNode, this._postContentNode);
        } else {
            this._hostNode.appendChild(newNode);
        }
        this._postContentNode = newNode;
        this._refreshSize();
    }

    _uninstall() {
        optimizedResize.remove(this._onResize);
        if (this._originalTask) this._originalTask.abort.abort();
    }
}

module.exports = PostContentControl;
