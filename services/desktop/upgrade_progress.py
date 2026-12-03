"""Show offline upgrade progress from both local desktop entry points."""
from queue import Empty, SimpleQueue
from threading import Thread


def open_with_upgrade_progress(prepared):
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("Vistara-pvi · 图库升级")
    root.resizable(False, False)
    root.protocol("WM_DELETE_WINDOW", root.iconify)
    frame = ttk.Frame(root, padding=24)
    frame.grid()
    stage = tk.StringVar(value="正在准备升级")
    detail = tk.StringVar(value="正在检查图库并获取维护锁…")
    ttk.Label(frame, textvariable=stage, font=("Segoe UI", 14, "bold")).grid(sticky="w")
    ttk.Label(frame, textvariable=detail, width=53, wraplength=420).grid(sticky="w", pady=(10, 14))
    bar = ttk.Progressbar(frame, mode="indeterminate", length=420)
    bar.grid(sticky="ew")
    bar.start(35)
    stages = {
        "BACKING_UP": "1 / 3　备份图库",
        "VERIFYING_BACKUP": "2 / 3　校验备份",
        "UPGRADING": "3 / 3　升级数据库",
        "STARTING": "正在打开图库",
        "OPENED": "图库已打开",
    }
    events = SimpleQueue()

    def work():
        try:
            result = prepared.open(
                confirm_upgrade=True, progress=lambda phase, label: events.put((phase, label))
            )
        except BaseException as exc:
            events.put(("error", exc))
        else:
            events.put(("result", result))

    outcome = None

    def update():
        nonlocal outcome
        while True:
            try:
                phase, value = events.get_nowait()
            except Empty:
                break
            if phase in {"error", "result"}:
                outcome = (phase, value)
                root.quit()
                return
            stage.set(stages[phase])
            detail.set(value)
        root.after(60, update)

    worker = Thread(target=work, name="pvi-library-upgrade")
    root.after(0, update)
    worker.start()
    try:
        root.mainloop()
    finally:
        root.destroy()
        worker.join()
    phase, value = outcome
    if phase == "error":
        raise value
    return value
