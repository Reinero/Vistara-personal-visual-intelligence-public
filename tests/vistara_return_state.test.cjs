const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function fixture() {
    const source = fs.readFileSync(path.join(__dirname, "../apps/szuru-preview/pvi_library.js"), "utf8");
    const values = new Map();
    const calls = [];
    const context = vm.createContext({
        module: {},
        require(name) {
            if (name === "./router.js") return {show: (...args) => calls.push(args)};
            if (name === "./pvi_browse.js") return {homeUrl: state => JSON.stringify(state)};
            return {};
        },
        sessionStorage: {
            get length() { return values.size; },
            key: index => [...values.keys()][index],
            getItem: key => values.get(key) ?? null,
            setItem: (key, value) => values.set(key, value),
            removeItem: key => values.delete(key),
        },
    });
    vm.runInContext(source, context);
    return {context, values, calls};
}

test("malformed route or stored anchor can fall back safely", () => {
    const {context, values, calls} = fixture();
    assert.equal(context.returnFromDetail({home: "{"}, "image"), false);
    assert.equal(context.returnFromDetail({home: '{"offset":-42}'}, "image"), false);
    values.set("pvi-gallery-return-v2", "{");
    values.set("pvi-library-return:{}", "{");
    assert.equal(context.returnFromDetail({home: "{}"}, "image"), true);
    assert.equal(calls[0][1].selectedAsset, "image");
    assert.equal(calls[0][1].galleryAnchor, undefined);
});

test("saved anchors are bounded and legacy keys are cleaned up", () => {
    const {context, values, calls} = fixture();
    values.set("pvi-library-return:old", "{}");
    values.set("unrelated", "keep");
    for (let n = 0; n < 40; n++) {
        context.saveReturn(JSON.stringify({offset: n * 42}), {offset: n * 42, top: 100}, "entry");
    }
    assert.equal(JSON.parse(values.get("pvi-gallery-return-v2")).length, 24);
    assert.equal(values.has("pvi-library-return:old"), false);
    assert.equal(values.get("unrelated"), "keep");
    assert.equal(context.returnFromDetail({home: '{"offset":1638}'}, "image"), true);
    assert.equal(calls[0][1].galleryAnchor.offset, 1638);
    assert.equal(calls[0][1].selectedEntry, "entry");
});
