"use strict";

const router = require("../router.js");
const preview = require("../pvi_detail_preview.js");
const views = require("../util/views.js");
const uri = require("../util/uri.js");
const keyboard = require("../util/keyboard.js");
const Touch = require("../util/touch.js");
const PostContentControl = require("../controls/post_content_control.js");
const PostNotesOverlayControl = require("../controls/post_notes_overlay_control.js");
const PostReadonlySidebarControl = require("../controls/post_readonly_sidebar_control.js");
const PostEditSidebarControl = require("../controls/post_edit_sidebar_control.js");
const CommentControl = require("../controls/comment_control.js");
const CommentListControl = require("../controls/comment_list_control.js");

const template = views.getTemplate("post-main");
const pvi = require("../pvi_browse.js");
const personalLibrary = require("../pvi_library.js");
const detailWorkspace = require("../vistara_detail.js");

let lastDisplay = -Infinity;

class PostMainView {
    constructor(ctx) {
        this._hostNode = document.getElementById("content-holder");

        const sourceNode = template(ctx);
        const postContainerNode = sourceNode.querySelector(".post-container");
        const sidebarNode = sourceNode.querySelector(".sidebar");
        views.replaceContent(this._hostNode, sourceNode);
        views.syncScrollPosition();
        const detailLayout = detailWorkspace.structure(sourceNode, ctx);

        sourceNode.querySelector(".pvi-return").addEventListener("click", () => {
            if (personalLibrary.returnFromDetail(ctx.parameters, ctx.post.id)) return;
            const { query, source, offset, snapshot, terms, mode, sort } = ctx.parameters;
            const scrollY = Number(sessionStorage.getItem("pvi-szuru-return:" + snapshot + ":" + (offset || 0)));
            router.show(pvi.homeUrl({tab:"folders", source, offset, terms, mode, order:sort}), {
                scrollX: 0,
                scrollY: scrollY || 0,
                selectedAsset: ctx.post.id,
            });
        });
        sourceNode.addEventListener("error", (event) => {
            if (event.target.matches(".post-content img:not([data-pvi-preview-placeholder])")) {
                sourceNode.querySelector(".pvi-image-error").hidden = false;
            }
        }, true);

        this._postContentControl = new PostContentControl(
            postContainerNode,
            ctx.post,
            () => [Math.max(1, postContainerNode.clientWidth), Math.max(1, postContainerNode.clientHeight)],
            undefined,
            ctx.loadedImage
        );

        if (ctx.loadedImage.dataset.pviPreviewPlaceholder) {
            const fallback = ctx.loadedImage;
            ctx.image.then(image => {
                if (!ctx.isSelected()) return preview.release(image);
                this._postContentControl.replacePrepared(fallback, image);
                if (image.dataset.pviPsdFit) {
                    // Superseded pages never start an upgrade. The authorized
                    // fit remains usable when a larger composite is unsupported.
                    let high;
                    const timer = setTimeout(() => {
                        if (!ctx.isSelected() || !image.isConnected) return;
                        high = preview.prepare(ctx.post.id, false, true, true);
                        high.promise.then(frame => {
                            if (!ctx.isSelected()) return preview.release(frame);
                            this._postContentControl.replacePrepared(image, frame);
                        }).catch(() => {
                            if (ctx.isSelected() && image.isConnected) {
                                const message = sourceNode.querySelector(".pvi-image-error");
                                message.hidden = false;
                                message.textContent = "高清合成图暂不可用，当前显示适屏预览。";
                            }
                        });
                    }, 650);
                    views.monitorNodeRemoval(image, () => {
                        clearTimeout(timer);
                        if (high) high.abort.abort();
                    });
                }
            }).catch(error => {
                if (!ctx.isSelected() || !sourceNode.isConnected || error.name === "AbortError") return;
                const message = sourceNode.querySelector(".pvi-image-error");
                message.hidden = false;
                message.textContent = (error.message || "图片暂不可读。")
                    + (fallback.naturalWidth ? "当前显示缩略图。" : "");
            });
        }
        this._postNotesOverlayControl = new PostNotesOverlayControl(
            postContainerNode.querySelector(".post-overlay"),
            ctx.post
        );

        if (ctx.post.type === "video" || ctx.post.type === "flash") {
            this._postContentControl.disableOverlay();
        }

        this._installSidebar(ctx);
        // File metadata, people, feedback and tag reads are independent of the
        // visible frame. Superseded pages must never start those fan-outs.
        let inspectorMounted = false;
        const loadInspector = () => {
            if (!inspectorMounted && ctx.isSelected() && sidebarNode.isConnected) {
                inspectorMounted = true;
                pvi.postTags(sidebarNode, ctx.parameters, ctx.post.id, ctx.navigation, detailWorkspace.fileInfo(ctx.post));
            }
        };
        if (ctx.editMode) loadInspector();
        else {
            // A sequence of short visits otherwise launches four competing
            // library reads per frame. Explicit interaction always wins.
            const now = performance.now();
            const delay = now - lastDisplay < 750 ? 650 : 210;
            lastDisplay = now;
            const timer = setTimeout(loadInspector, delay);
            views.monitorNodeRemoval(sidebarNode, () => clearTimeout(timer));
            sidebarNode.addEventListener("pointerdown", loadInspector, {once:true});
            sidebarNode.addEventListener("focusin", loadInspector, {once:true});
            detailLayout.inspectorToggle.addEventListener("click", loadInspector, {once:true});
            ctx.ensureInspector = loadInspector;
        }
        this._installCommentForm();
        this._installComments(ctx.post.comments);

        const showPreviousImage = () => {
            if (!ctx.editMode) {
                detailWorkspace.stepRelative(ctx, -1);
            } else if (ctx.prevPostId) {
                router.show(ctx.getPostEditUrl(ctx.prevPostId, ctx.parameters));
            }
        };

        const showNextImage = () => {
            if (!ctx.editMode) {
                detailWorkspace.stepRelative(ctx, 1);
            } else if (ctx.nextPostId) {
                router.show(ctx.getPostEditUrl(ctx.nextPostId, ctx.parameters));
            }
        };

        detailWorkspace.connect(sourceNode, detailLayout, this._postContentControl, ctx, showPreviousImage, showNextImage);

        keyboard.bind("e", () => {
            if (ctx.editMode) {
                router.show(uri.formatClientLink("post", ctx.post.id));
            } else {
                router.show(uri.formatClientLink("post", ctx.post.id, "edit"));
            }
        });
        if (ctx.editMode) {
            keyboard.bind(["a", "left"], showPreviousImage);
            keyboard.bind(["d", "right"], showNextImage);
        }
        keyboard.bind("del", (e) => {
            if (ctx.editMode) {
                this.sidebarControl._evtDeleteClick(e);
            }
        });

        new Touch(
            postContainerNode,
            () => {
                if (!ctx.editMode && !postContainerNode.classList.contains("can-pan")) {
                    showPreviousImage();
                }
            },
            () => {
                if (!ctx.editMode && !postContainerNode.classList.contains("can-pan")) {
                    showNextImage();
                }
            }
        );
    }

    _installSidebar(ctx) {
        const sidebarContainerNode = document.querySelector(
            "#content-holder .sidebar-container"
        );

        if (ctx.editMode) {
            this.sidebarControl = new PostEditSidebarControl(
                sidebarContainerNode,
                ctx.post,
                this._postContentControl,
                this._postNotesOverlayControl
            );
        } else {
            this.sidebarControl = new PostReadonlySidebarControl(
                sidebarContainerNode,
                ctx.post,
                this._postContentControl
            );
        }
    }

    _installCommentForm() {
        const commentFormContainer = document.querySelector(
            "#content-holder .comment-form-container"
        );
        if (!commentFormContainer) {
            return;
        }

        this.commentControl = new CommentControl(
            commentFormContainer,
            null,
            true
        );
    }

    _installComments(comments) {
        const commentsContainerNode = document.querySelector(
            "#content-holder .comments-container"
        );
        if (!commentsContainerNode) {
            return;
        }

        this.commentListControl = new CommentListControl(
            commentsContainerNode,
            comments
        );
    }
}

module.exports = PostMainView;
