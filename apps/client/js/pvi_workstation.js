"use strict";
async function call(
    action,
    identity,
    body = {},
    query = {},
    key = crypto.randomUUID(),
    signal,
) {
    const response = await fetch("/api/pvi/workstation", {
        method: "POST",
        signal,
        headers: { "Content-Type": "application/json", "Idempotency-Key": key },
        body: JSON.stringify({ action, identity, body, query }),
    });
    const data = await response.json();
    if (!response.ok) throw Object.assign(new Error(data.description || "请求失败"), {status: response.status, code: data.code, details: data.details});
    return data;
}
module.exports={call};
