"use strict";

const {element, button} = require("./pvi_browse.js");
const {icon} = require("./vistara_shell.js");

function inspector(layers, actions) {
    const pane = element("aside", "", {"aria-label": "图层检查器"});
    const title = element("div", "", {class: "pvi-psd-inspector-head"});
    title.append(element("h3", "图层"), element("span", layers.filter(layer => !layer.group).length + " 个图层"));
    const tree = element("div", "", {class: "pvi-psd-tree", "aria-label": "图层树"});
    const props = element("section", "", {class: "pvi-psd-properties", "aria-label": "所选图层属性"});
    const selection = element("strong"), blend = element("span"), level = element("output");
    const opacity = element("input", "", {type:"range", min:0, max:100, "aria-label":"所选图层不透明度"});
    const solo = button("独立预览图层", actions.solo), restore = button("恢复全部图层", actions.restore);
    const property = (label, value) => {
        const row = element("div");
        row.append(element("span", label), value);
        return row;
    };
    props.append(selection, property("混合模式", blend), property("不透明度", level), opacity, solo, restore);
    pane.append(title, tree, props);
    const parents = new Map([[null, tree]]), controls = new Map();
    for (const layer of layers) {
        const block = element("div", "", {class:"pvi-psd-layer"});
        const row = element("div", "", {class:"pvi-psd-row"});
        const label = layer.name || (layer.group ? "未命名组" : "未命名图层");
        const eye = button("", () => actions.toggle(layer.id), "切换图层 " + label);
        const shown = icon("eye"), hidden = icon("eye-slash");
        eye.className = "pvi-psd-eye";
        eye.append(shown, hidden);
        const pick = button(label, () => actions.select(layer.id));
        pick.className = "pvi-psd-pick";
        row.append(eye, pick);
        block.append(row);
        if (layer.group) {
            const children = element("div", "", {class:"pvi-psd-children"});
            const fold = button("", () => {
                children.hidden = !children.hidden;
                fold.setAttribute("aria-expanded", String(!children.hidden));
            }, "展开或折叠 " + label);
            fold.setAttribute("aria-expanded", "true");
            fold.className = "pvi-psd-fold";
            fold.append(icon("angle-down"));
            row.append(fold);
            parents.set(layer.id, children);
            block.append(children);
        }
        controls.set(layer.id, {label, layer, pick, eye, shown, hidden});
        parents.get(layer.parent).append(block);
    }
    opacity.addEventListener("input", () => actions.opacity(Number(opacity.value)));
    return {
        pane,
        label: id => controls.get(id).label,
        update(state) {
            for (const [id, {label, layer, pick, eye, shown, hidden}] of controls) {
                const visible = state.visibility.has(id) ? state.visibility.get(id) : layer.visible;
                shown.hidden = !visible;
                hidden.hidden = visible;
                eye.setAttribute("aria-label", (visible ? "隐藏图层 " : "显示图层 ") + label);
                eye.setAttribute("aria-pressed", String(visible));
                pick.setAttribute("aria-pressed", String(id === state.selected));
            }
            const selected = controls.get(state.selected);
            solo.disabled = opacity.disabled = !selected;
            restore.disabled = !controls.size;
            selection.textContent = selected ? selected.label : "";
            const modes = {normal:"正常", pass_through:"穿透", multiply:"正片叠底", screen:"滤色"};
            blend.textContent = selected ? modes[selected.layer.blend] || selected.layer.blend : "—";
            opacity.value = selected ? state.opacity.get(state.selected) || 0 : 100;
            if (selected && !state.opacity.has(state.selected)) opacity.value = selected.layer.opacity;
            level.textContent = selected ? opacity.value + "%" : "—";
        },
    };
}

module.exports = {inspector};
