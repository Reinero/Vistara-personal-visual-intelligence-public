"use strict";

const router = require("../router.js");
const api = require("../api.js");
const uri = require("../util/uri.js");
const misc = require("../util/misc.js");
const settings = require("../models/settings.js");
const Comment = require("../models/comment.js");
const Post = require("../models/post.js");
const PostList = require("../models/post_list.js");
const PostMainView = require("../views/post_main_view.js");
const BasePostController = require("./base_post_controller.js");
const EmptyView = require("../views/empty_view.js");
const preview = require("../pvi_detail_preview.js");
const detailWorkspace = require("../vistara_detail.js");

class PostMainController extends BasePostController {
    constructor(ctx, editMode) {
        super(ctx);

        const parameters = ctx.parameters;
        const scope = JSON.stringify([parameters.home, parameters.query, parameters.terms,
            parameters.source, parameters.mode, parameters.sort, parameters.snapshot, parameters.people]);
        detailWorkspace.beginNavigation(ctx, editMode);
        preview.selecting(scope, parameters.id);
        const preferOriginal = settings.get().fitMode === "fit-original";
        let original = false;
        const loading = preview.opening("正在打开图片…");
        const started = performance.now();
        const timings = {};
        const measure = (name, pending) => pending.then(value => {
            timings[name] = performance.now() - started;
            if (decoded) decoded.dataset.pviNavigationTimings = JSON.stringify(timings);
            return value;
        });
        const postRequest = measure("visibility", Post.get(parameters.id, {noProgress: true}));
        const navigation = measure("adjacent", preview.neighbors(scope, parameters.id, id => PostList.getAround(id, parameters, {noProgress: true})))
            .catch(() => null);
        let decoded, neighbors, skipped = false;
        navigation.then(value => { neighbors = value; });
        const image = measure("image", postRequest.then(post => {
            if (router.ctx !== ctx) throw new Error("预览加载已取消");
            skipped = !editMode && detailWorkspace.skipIntermediate(ctx, neighbors, parameters.id);
            if (skipped) throw new Error("预览加载已取消");
            original = preferOriginal && preview.originalSupported(post);
            return preview.take(scope, parameters.id, original, post.assetFormat === "PSD", preview.largeGif(post),
                post.previewBinding, ready => { decoded = ready; });
        })).then(ready => {
            if (router.ctx !== ctx) {
                preview.release(ready);
                throw new Error("预览加载已取消");
            }
            ready.dataset.pviNavigationTimings = JSON.stringify(timings);
            decoded = ready;
            return ready;
        });
        image.catch(() => {});
        postRequest.then(
            async post => {
                if (skipped || router.ctx !== ctx) return;
                const committed = detailWorkspace.commitNavigation(ctx);
                if (committed !== true && (!await committed || router.ctx !== ctx)) {
                    image.then(preview.release, () => {});
                    return;
                }
                const loadedImage = decoded || new Image();
                if (!decoded) {
                    loadedImage.dataset.pviPreviewPlaceholder = "true";
                    loadedImage.alt = "";
                    // Most fits arrive before a second disk read for a
                    // thumbnail would finish. Keep feedback for slow sources.
                    const fallback = setTimeout(() => {
                        if (router.ctx === ctx && loadedImage.isConnected) loadedImage.src = post.thumbnailUrl;
                    }, 110);
                    image.then(() => clearTimeout(fallback), () => {
                        clearTimeout(fallback);
                        if (router.ctx === ctx && !loadedImage.src) loadedImage.src = post.thumbnailUrl;
                    });
                    loading.update("正在加载清晰预览…");
                }
                this._post = post;
                const replaceStarted = performance.now();
                this._view = new PostMainView({
                    post: post,
                    loadedImage,
                    isSelected: () => router.ctx === ctx,
                    editMode: editMode,
                    image,
                    navigation,
                    canEditPosts: api.hasPrivilege("posts:edit"),
                    canDeletePosts: api.hasPrivilege("posts:delete"),
                    canFeaturePosts: api.hasPrivilege("posts:feature"),
                    canListComments: api.hasPrivilege("comments:list"),
                    canCreateComments: api.hasPrivilege("comments:create"),
                    parameters: parameters,
                });

                timings.replace = performance.now() - replaceStarted;
                if (decoded) decoded.dataset.pviNavigationTimings = JSON.stringify(timings);
                image.finally(loading.done).catch(() => {});
                Promise.all([navigation, image]).then(([around]) => {
                    if (router.ctx !== ctx) return;
                    if (!original && around) preview.warm(scope, around);
                    else preview.clear();
                }).catch(() => {});

                if (this._view.sidebarControl) {
                    this._view.sidebarControl.addEventListener(
                        "favorite",
                        (e) => this._evtFavoritePost(e)
                    );
                    this._view.sidebarControl.addEventListener(
                        "unfavorite",
                        (e) => this._evtUnfavoritePost(e)
                    );
                    this._view.sidebarControl.addEventListener("score", (e) =>
                        this._evtScorePost(e)
                    );
                    this._view.sidebarControl.addEventListener(
                        "fitModeChange",
                        (e) => this._evtFitModeChange(e)
                    );
                    this._view.sidebarControl.addEventListener("change", (e) =>
                        this._evtPostChange(e)
                    );
                    this._view.sidebarControl.addEventListener("submit", (e) =>
                        this._evtUpdatePost(e)
                    );
                    this._view.sidebarControl.addEventListener(
                        "feature",
                        (e) => this._evtFeaturePost(e)
                    );
                    this._view.sidebarControl.addEventListener("delete", (e) =>
                        this._evtDeletePost(e)
                    );
                    this._view.sidebarControl.addEventListener("merge", (e) =>
                        this._evtMergePost(e)
                    );
                }

                if (this._view.commentControl) {
                    this._view.commentControl.addEventListener("change", (e) =>
                        this._evtCommentChange(e)
                    );
                    this._view.commentControl.addEventListener("submit", (e) =>
                        this._evtCreateComment(e)
                    );
                }

                if (this._view.commentListControl) {
                    this._view.commentListControl.addEventListener(
                        "submit",
                        (e) => this._evtUpdateComment(e)
                    );
                    this._view.commentListControl.addEventListener(
                        "score",
                        (e) => this._evtScoreComment(e)
                    );
                    this._view.commentListControl.addEventListener(
                        "delete",
                        (e) => this._evtDeleteComment(e)
                    );
                }
            },
            (error) => {
                image.then(preview.release, () => {});
                loading.done();
                if (router.ctx !== ctx) return;
                detailWorkspace.cancelRelative();
                // Capturing the previous image in the constructor context links
                // each live view to every detached view in the browsing session.
                // A failed visibility check must not re-enable the previous
                // asset's edit controls under a different route.
                if (!history.state || history.state.path !== ctx.canonicalPath) ctx.pushState();
                this._view = new EmptyView();
                this._view.showError(error.message);
            }
        );
    }

    _evtFitModeChange(e) {
        const browsingSettings = settings.get();
        browsingSettings.fitMode = e.detail.mode;
        settings.save(browsingSettings);
    }

    _evtFeaturePost(e) {
        this._view.sidebarControl.disableForm();
        this._view.sidebarControl.clearMessages();
        e.detail.post.feature().then(
            () => {
                this._view.sidebarControl.showSuccess("Post featured.");
                this._view.sidebarControl.enableForm();
            },
            (error) => {
                this._view.sidebarControl.showError(error.message);
                this._view.sidebarControl.enableForm();
            }
        );
    }

    _evtMergePost(e) {
        router.show(uri.formatClientLink("post", e.detail.post.id, "merge"));
    }

    _evtDeletePost(e) {
        this._view.sidebarControl.disableForm();
        this._view.sidebarControl.clearMessages();
        e.detail.post.delete().then(
            () => {
                misc.disableExitConfirmation();
                const ctx = router.show(uri.formatClientLink("posts"));
                ctx.controller.showSuccess("Post deleted.");
            },
            (error) => {
                this._view.sidebarControl.showError(error.message);
                this._view.sidebarControl.enableForm();
            }
        );
    }

    _evtUpdatePost(e) {
        this._view.sidebarControl.disableForm();
        this._view.sidebarControl.clearMessages();
        const post = e.detail.post;
        if (e.detail.safety !== undefined && e.detail.safety !== null) {
            post.safety = e.detail.safety;
        }
        if (e.detail.flags !== undefined && e.detail.flags !== null) {
            post.flags = e.detail.flags;
        }
        if (e.detail.relations !== undefined && e.detail.relations !== null) {
            post.relations = e.detail.relations;
        }
        if (e.detail.content !== undefined && e.detail.content !== null) {
            post.newContent = e.detail.content;
        }
        if (e.detail.thumbnail !== undefined && e.detail.thumbnail !== null) {
            post.newThumbnail = e.detail.thumbnail;
        }
        if (e.detail.source !== undefined && e.detail.source !== null) {
            post.source = e.detail.source;
        }
        post.save().then(
            () => {
                this._view.sidebarControl.showSuccess("Post saved.");
                this._view.sidebarControl.enableForm();
                misc.disableExitConfirmation();
            },
            (error) => {
                this._view.sidebarControl.showError(error.message);
                this._view.sidebarControl.enableForm();
            }
        );
    }

    _evtPostChange(e) {
        misc.enableExitConfirmation();
    }

    _evtCommentChange(e) {
        misc.enableExitConfirmation();
    }

    _evtCreateComment(e) {
        this._view.commentControl.disableForm();
        const comment = Comment.create(this._post.id);
        comment.text = e.detail.text;
        comment.save().then(
            () => {
                this._post.comments.add(comment);
                this._view.commentControl.exitEditMode();
                this._view.commentControl.enableForm();
                misc.disableExitConfirmation();
            },
            (error) => {
                this._view.commentControl.showError(error.message);
                this._view.commentControl.enableForm();
            }
        );
    }

    _evtUpdateComment(e) {
        // TODO: disable form
        e.detail.comment.text = e.detail.text;
        e.detail.comment.save().catch((error) => {
            e.detail.target.showError(error.message);
            // TODO: enable form
        });
    }

    _evtScoreComment(e) {
        e.detail.comment
            .setScore(e.detail.score)
            .catch((error) => window.alert(error.message));
    }

    _evtDeleteComment(e) {
        e.detail.comment
            .delete()
            .catch((error) => window.alert(error.message));
    }

    _evtScorePost(e) {
        if (!api.hasPrivilege("posts:score")) {
            return;
        }
        e.detail.post
            .setScore(e.detail.score)
            .catch((error) => window.alert(error.message));
    }

    _evtFavoritePost(e) {
        if (!api.hasPrivilege("posts:favorite")) {
            return;
        }
        e.detail.post
            .addToFavorites()
            .catch((error) => window.alert(error.message));
    }

    _evtUnfavoritePost(e) {
        if (!api.hasPrivilege("posts:favorite")) {
            return;
        }
        e.detail.post
            .removeFromFavorites()
            .catch((error) => window.alert(error.message));
    }
}

module.exports = (router) => {
    router.enter(["post", ":id"], (ctx) => {
        ctx.controller = new PostMainController(ctx, false);
    });
};
