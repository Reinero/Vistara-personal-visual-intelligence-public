"use strict";

const { element, button } = require("./pvi_browse.js");
const { call } = require("./pvi_workstation.js");

function confirmDelete(asset, opener) {
    const dialog = element("dialog", "", {class: "pvi-tag-dialog", "aria-label": "删除图片文件"});
    const status = element("p", "正在读取原文件位置…", {role: "status"});
    const choices = element("select", "", {"aria-label": "选择要删除的原文件"});
    choices.hidden = true;
    const cancel = button("取消", () => dialog.close());
    const confirm = button("确认永久删除", async () => {
        const file = files[Number(choices.value)];
        if (!file || !choices.value) return;
        confirm.disabled = cancel.disabled = choices.disabled = true;
        status.textContent = "正在核对并删除原文件…";
        try {
            const result = await call("delete_file", asset, {
                file_id: file.file_id, revision: file.revision, identity: file.identity, permanent: true,
            }, {}, key);
            dialog.close();
            const back = document.querySelector(".post-view .pvi-return");
            if (back && !result.available) back.click();
            else location.reload();
        } catch (error) {
            status.textContent = error.message;
            confirm.disabled = cancel.disabled = choices.disabled = false;
        }
    });
    const key = crypto.randomUUID();
    let files = [];
    choices.addEventListener("change", () => { confirm.disabled = !choices.value; });
    confirm.disabled = true;
    dialog.append(element("h2", "删除图片文件"), element("p", "此操作会永久删除所选的磁盘原文件。"),
        choices, status, cancel, confirm);
    dialog.addEventListener("cancel", event => { if (cancel.disabled) event.preventDefault(); });
    dialog.addEventListener("close", () => {
        dialog.remove();
        if (opener && opener.isConnected) opener.focus({preventScroll: true});
    }, {once: true});
    document.body.append(dialog);
    dialog.showModal();
    cancel.focus();
    call("files", asset).then(result => {
        if (!dialog.open) return;
        files = result.files;
        if (!files.length) {
            status.textContent = "没有可删除的原文件。";
            return;
        }
        if (files.length > 1) choices.add(new Option("请选择一个原文件", ""));
        files.forEach((file, i) => choices.add(new Option(file.path, String(i))));
        choices.hidden = false;
        confirm.disabled = files.length > 1;
        status.textContent = files.length > 1 ? "此图片有多个副本，只删除选中的文件。" : "";
    }).catch(error => { status.textContent = error.message; });
}

module.exports = {confirmDelete};
