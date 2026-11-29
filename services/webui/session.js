(async () => {
    const token = new URLSearchParams(location.hash.slice(1)).get("ticket");
    if (!token) return;
    history.replaceState(null, "", location.pathname + location.search);
    const status = document.getElementById("session-status");
    if (!status) return;
    try {
        const response = await fetch("/ui-session", {method:"POST", headers:{Authorization:"Bearer " + token}});
        if (response.ok) return location.replace(location.pathname === "/session" ? "/" : location.pathname + location.search);
    } catch {}
    status.textContent = "会话已失效，请重新打开项目。";
})();
