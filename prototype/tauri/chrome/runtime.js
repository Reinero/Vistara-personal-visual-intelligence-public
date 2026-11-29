const $ = id => document.getElementById(id);
const invoke = (action, job) => window.__TAURI_INTERNALS__.invoke("runtime_action", {action, job});
let phase = "";
let confirming = false;
let notice = "";
const labels = {
    RUNNING: "后台正在运行。",
    STARTING_STOP: "正在发送停止请求…",
    STOP_REQUESTED: "已受理，正在等待后台安全退出…",
    STOPPING: "正在等待后台和作业释放运行锁…",
    STOP_PENDING: "后台仍在退出，请稍后刷新。",
    STOPPED: "后台已退出，运行锁已释放。",
    BUSY: "后台状态变化中，请刷新确认。",
    ERROR: "暂时无法确认后台状态。",
};
const pending = () => ["STARTING_STOP", "STOP_REQUESTED", "STOPPING"].includes(phase);
let refreshTimer;

function render(event) {
    if (!event) return;
    phase = event.state;
    document.body.dataset.phase = phase;
    $("status").textContent = labels[phase] + (phase === "RUNNING" ? " " + event.active + " 项作业待处理或运行中。" : "");
    notice = event.notice || event.message || "";
    $("notice").textContent = notice;
    $("notice").hidden = !notice;
    $("ask").hidden = phase !== "RUNNING" || confirming;
    $("exit").hidden = phase !== "STOPPED";
    $("background").hidden = phase === "STOPPED";
    $("refresh").disabled = ["STARTING_STOP", "STOP_REQUESTED"].includes(phase);
    $("confirm").hidden = !confirming || phase !== "RUNNING";
    const jobs = event.retryable || [];
    $("jobs").hidden = !jobs.length;
    $("retryable").replaceChildren(...jobs.map(job => {
        const row = document.createElement("li");
        const label = document.createElement("span");
        label.textContent = ({CANCELLED: "已取消", FAILED: "失败", PARTIAL: "部分完成"}[job.state] || job.state)
            + " · " + (job.collection || "图库入库");
        const retry = document.createElement("button");
        retry.type = "button";
        retry.textContent = phase === "RUNNING" ? "重试入库" : "重新打开后可重试";
        retry.disabled = phase !== "RUNNING";
        retry.addEventListener("click", async () => {
            retry.disabled = true;
            await send("retry", job.job_id);
        });
        row.append(label, retry);
        return row;
    }));
    clearTimeout(refreshTimer);
    if (phase === "STOPPING" || phase === "STOP_PENDING") {
        refreshTimer = setTimeout(() => send("activity"), 1000);
    }
}

async function send(action, job) {
    try {
        const reply = await invoke(action, job);
        // A refresh already in flight cannot roll back an accepted stop.
        if (!(action === "activity" && pending() && reply?.state === "RUNNING")) render(reply);
    } catch (message) {
        render({state: "ERROR", message: String(message)});
    }
}

window.renderRuntime = render;
window.openRuntime = confirm => {
    if (pending()) return;
    confirming = confirm;
    send("activity").then(() => {
        if (!$("confirm").hidden) $("cancel").focus();
    });
};
$("ask").addEventListener("click", () => {
    confirming = true;
    $("confirm").hidden = false;
    $("ask").hidden = true;
    $("cancel").focus();
});
$("cancel").addEventListener("click", () => {
    confirming = false;
    $("confirm").hidden = true;
    $("ask").hidden = false;
    $("ask").focus();
});
$("stop").addEventListener("click", () => {
    confirming = false;
    render({state: "STARTING_STOP"});
    send("stop");
});
for (const [id, action] of [["refresh", "activity"], ["background", "background"], ["exit", "exit"]]) {
    $(id).addEventListener("click", () => send(action));
}
window.openRuntime(false);
