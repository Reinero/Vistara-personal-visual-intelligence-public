"use strict";

const settings = require("../models/settings.js");
const api = require("../api.js");
const uri = require("../util/uri.js");
const AbstractList = require("./abstract_list.js");
const Post = require("./post.js");

class PostList extends AbstractList {
    static getAround(id, parameters, options) {
        return api.get(
            uri.formatApiLink("post", id, "around", {
                query: parameters.query,
                source: parameters.source,
                snapshot: parameters.snapshot,
                terms: parameters.terms,
                mode: parameters.mode,
                sort: parameters.sort,
                home: parameters.home,
                people: parameters.people,
            }), options
        );
    }

    static search(parameters, offset, limit, fields) {
        return api
            .get(
                uri.formatApiLink("posts", {
                    query: parameters.query,
                    source: parameters.source,
                    snapshot: parameters.snapshot,
                    terms: parameters.terms,
                    mode: parameters.mode,
                    sort: parameters.sort,
                    offset: offset,
                    limit: limit,
                    fields: fields.join(","),
                })
            )
            .then((response) => {
                return Promise.resolve(
                    Object.assign({}, response, {
                        results: PostList.fromResponse(response.results),
                    })
                );
            });
    }

    static _decorateSearchQuery(text) {
        const browsingSettings = settings.get();
        const disabledSafety = [];
        if (api.safetyEnabled()) {
            for (let key of Object.keys(browsingSettings.listPosts)) {
                if (browsingSettings.listPosts[key] === false) {
                    disabledSafety.push(key);
                }
            }
            if (disabledSafety.length) {
                text = `-rating:${disabledSafety.join(",")} ${text}`;
            }
        }
        return text.trim();
    }

    hasPostId(testId) {
        for (let post of this._list) {
            if (post.id === testId) {
                return true;
            }
        }
        return false;
    }

    addById(id) {
        if (this.hasPostId(id)) {
            return;
        }

        let post = Post.fromResponse({ id: id });
        this.add(post);
    }

    removeById(testId) {
        for (let post of this._list) {
            if (post.id === testId) {
                this.remove(post);
            }
        }
    }
}

PostList._itemClass = Post;
PostList._itemName = "post";

module.exports = PostList;
