"""User-facing entry: resume a library, first use, or confirm a backed-up upgrade."""

import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
import webbrowser
from dataclasses import replace
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from pvi_core.kernel.tag_types import checksum
from pvi_core.kernel.types import PVIError
from services.desktop.onboarding import Onboarding


class Welcome(tk.Tk):
    def __init__(self, service=None, *, browser=None, automatic=True, minimize=True, config=None):
        super().__init__()
        self.title("PVI · 图片库")
        self.geometry("760x620")
        self.minsize(620, 480)
        self.service = service or Onboarding()
        self.browser = browser or webbrowser.open
        self.minimize_on_open = minimize
        self.events = queue.Queue()
        self.busy, self.alive, self.generation = False, True, 0
        self.entry = self.inspection = self.opened = None
        self.last_error = None
        self.basic = tk.BooleanVar(value=False)
        self.basic_trace = self.source_trace = None
        self.source = tk.StringVar()
        self.storage = tk.StringVar()
        self.status = tk.StringVar(value="正在查找你的图库…")
        style = ttk.Style(self)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("Welcome.TFrame", background="#f5f7fb")
        style.configure("Welcome.TLabel", background="#f5f7fb", foreground="#243047")
        style.configure(
            "Title.TLabel", background="#f5f7fb", foreground="#17233b", font=("Microsoft YaHei UI", 20)
        )
        style.configure("Welcome.TButton", padding=(12, 9))
        style.configure("Primary.TButton", padding=(16, 11), foreground="white", background="#355fc7")
        style.map("Primary.TButton", background=[("disabled", "#bac4d8"), ("active", "#284ca8")])
        self.shell = ttk.Frame(self, style="Welcome.TFrame", padding=22)
        self.shell.pack(fill="both", expand=True)
        self.title_text = tk.StringVar(value="PVI 图片库")
        ttk.Label(self.shell, textvariable=self.title_text, style="Title.TLabel").pack(anchor="w")
        ttk.Label(self.shell, text="浏览图片 · 自动打标 · 相册整理", style="Welcome.TLabel").pack(
            anchor="w", pady=(5, 14)
        )
        self.status_label = ttk.Label(
            self.shell, textvariable=self.status, style="Welcome.TLabel", wraplength=680
        )
        self.status_label.pack(anchor="w", fill="x", pady=(0, 10))
        self.progress = ttk.Progressbar(self.shell, mode="indeterminate")
        self.body_host = ttk.Frame(self.shell, style="Welcome.TFrame")
        self.body_host.pack(fill="both", expand=True)
        self.viewport = tk.Canvas(self.body_host, background="#f5f7fb", highlightthickness=0)
        scroll = ttk.Scrollbar(self.body_host, orient="vertical", command=self.viewport.yview)
        scroll.pack(side="right", fill="y")
        self.viewport.pack(side="left", fill="both", expand=True)
        self.viewport.configure(yscrollcommand=scroll.set)
        self.body = ttk.Frame(self.viewport, style="Welcome.TFrame")
        self.body_item = self.viewport.create_window((0, 0), window=self.body, anchor="nw")
        self.body.bind(
            "<Configure>", lambda _: self.viewport.configure(scrollregion=self.viewport.bbox("all"))
        )
        self.viewport.bind("<Configure>", self.resize_body)
        self.bind_all("<MouseWheel>", self.scroll_body)
        self.bind_all("<FocusIn>", self.reveal_focus)
        footer = ttk.Frame(self.shell, style="Welcome.TFrame")
        footer.pack(fill="x", pady=(12, 0))
        ttk.Button(footer, text="高级工具", command=self.advanced).pack(side="right")
        ttk.Label(footer, text="原图不移动、不上传", style="Welcome.TLabel").pack(side="left")
        self.protocol("WM_DELETE_WINDOW", self.close_window)
        self.after(50, self.collect)
        if automatic:
            self.after(100, lambda: self.select_path(config) if config else self.discover(resume=True))

    def note(self, text, parent=None):
        width = self.viewport.winfo_width()
        widget = ttk.Label(
            parent or self.body,
            text=text,
            style="Welcome.TLabel",
            wraplength=max(300, width - 10) if width > 1 else 660,
            justify="left",
        )
        widget.pack(anchor="w", fill="x", pady=6)
        return widget

    def button(self, text, action, primary=False, parent=None):
        widget = ttk.Button(
            parent or self.body,
            text=text,
            command=action,
            style="Primary.TButton" if primary else "Welcome.TButton",
        )
        widget.pack(anchor="w", pady=5)
        return widget

    def clear(self, title):
        for name in ("basic", "source"):
            trace = getattr(self, name + "_trace")
            if trace:
                getattr(self, name).trace_remove("write", trace)
                setattr(self, name + "_trace", None)
        for child in self.body.winfo_children():
            child.destroy()
        self.viewport.yview_moveto(0)
        self.title_text.set(title)

    def resize_body(self, event):
        self.viewport.itemconfigure(self.body_item, width=event.width)
        self.status_label.configure(wraplength=max(300, event.width))
        for widget in self.controls(self.body):
            if isinstance(widget, ttk.Label):
                widget.configure(wraplength=max(300, event.width - 10))

    def scroll_body(self, event):
        if event.widget.winfo_toplevel() == self and not isinstance(event.widget, (tk.Listbox, ttk.Combobox)):
            self.viewport.yview_scroll(-int(event.delta / 120), "units")

    def reveal_focus(self, event):
        widget = event.widget
        if not isinstance(widget, (ttk.Button, ttk.Entry, ttk.Checkbutton)) or not str(widget).startswith(
            str(self.body) + "."
        ):
            return
        self.after_idle(lambda: self.reveal_widget(widget))

    def reveal_widget(self, widget):
        if not self.alive or not widget.winfo_exists():
            return
        self.update_idletasks()
        y = widget.winfo_rooty() - self.body.winfo_rooty()
        top, height = self.viewport.canvasy(0), self.viewport.winfo_height()
        total = max(1, self.body.winfo_height())
        if y < top:
            self.viewport.yview_moveto(max(0, y) / total)
        elif y + widget.winfo_height() > top + height:
            self.viewport.yview_moveto(max(0, y + widget.winfo_height() - height) / total)

    def controls(self, parent):
        for child in parent.winfo_children():
            yield child
            yield from self.controls(child)

    def run(self, label, work, done):
        if self.busy:
            return
        self.generation += 1
        generation = self.generation
        self.busy = True
        self.status.set(label)
        self.progress.pack(before=self.body_host, fill="x", pady=(0, 10))
        self.progress.start(12)
        states = []
        for widget in self.controls(self.shell):
            if isinstance(widget, (ttk.Button, ttk.Entry, ttk.Checkbutton, ttk.Combobox)):
                states.append((widget, str(widget.cget("state"))))
                widget.configure(state="disabled")

        def worker():
            try:
                result, error = work(), None
            except Exception as exc:
                result, error = None, exc
            self.events.put(("done", generation, result, error, done, states))

        threading.Thread(target=worker, daemon=True).start()

    def progress_message(self, *values):
        self.events.put(("progress", self.generation, str(values[-1])))

    def collect(self):
        try:
            event = self.events.get_nowait()
        except queue.Empty:
            pass
        else:
            if event[1] == self.generation:
                if event[0] == "progress":
                    self.status.set(event[2])
                else:
                    _, _, result, error, done, states = event
                    self.busy = False
                    self.progress.stop()
                    self.progress.pack_forget()
                    for widget, state in states:
                        if widget.winfo_exists():
                            widget.configure(state=state)
                    if error:
                        self.failure(error)
                    else:
                        try:
                            done(result)
                        except Exception as exc:
                            self.failure(exc)
        if self.alive:
            self.after(50, self.collect)

    def report_callback_exception(self, exc_type, exc, traceback):
        self.failure(exc)

    def failure(self, exc):
        self.last_error = exc
        self.clear("暂时没有打开图库")
        text = exc.message if isinstance(exc, PVIError) else "操作没有完成。请保留现有资料，重新检查后再试。"
        self.status.set(text)
        details = getattr(exc, "details", {})
        backup = details.get("backup")
        if backup:
            self.note("已有备份保留在：" + str(backup))
        if self.owned_pending() and self.entry:
            self.note("本次后台进程尚未退出，打开流程还没有完成。不会重复启动，也不会悄悄切换到另一份图库。")
            self.button("继续等待并打开", lambda: self.select_entry(self.entry, auto_open=True), primary=True)
            self.button("安全停止并退出", self.stop_and_close)
            return
        if details.get("config_paths"):
            paths = list(details["config_paths"])
            self.note("发现多份运行设置，可以查看对应图库和计算设置后选择。")

            def choices():
                rows = []
                for path in paths[:20]:
                    entry = self.service.select(path)
                    rows.append({"entry": entry, "inspection": self.service.inspect(entry), "is_last": False})
                return {"candidates": rows, "issues": []}

            self.button(
                "查看可用图库设置", lambda: self.run("正在读取候选图库…", choices, self.found), primary=True
            )
        elif self.entry:
            self.button("重新检查并继续", lambda: self.select_entry(self.entry, auto_open=True), primary=True)
        else:
            self.button("重新查找图库", self.discover, primary=True)
        if getattr(exc, "code", "") in {"NOT_A_PVI_LIBRARY", "PROJECT_CONFIG_NOT_RUNTIME"}:
            self.button("选择图片文件夹，开始新图库", self.new_library)
        self.button("返回选择", self.discover)

    def owned_pending(self):
        child = getattr(self.service.runtime, "child", None)
        return child is not None and child.poll() is None

    def discover(self, resume=False):
        if self.busy:
            return
        if self.owned_pending() and self.entry:
            self.failure(PVIError("START_PENDING", "请先处理正在启动的图库", 409))
            return
        self.entry = self.inspection = None
        self.run("正在查找上次使用的图库…", self.service.discover, lambda result: self.found(result, resume))

    def found(self, result, resume=False):
        candidates = result["candidates"]
        last = [item for item in candidates if item.get("is_last")]
        if resume and len(last) == 1:
            self.select_entry(last[0]["entry"], auto_open=True)
            return
        self.clear("选择要打开的图库" if candidates else "欢迎使用 PVI")
        self.status.set(
            "找到以前的图库记录，请选择。"
            if candidates
            else "先选择图片文件夹。资料会保存在应用默认位置，无需配置文件。"
        )
        if candidates:
            # A bounded list remains usable if old failed starts left several profiles.
            frame = ttk.Frame(self.body)
            frame.pack(fill="both", expand=True, pady=5)
            listing = tk.Listbox(frame, height=min(5, len(candidates)), exportselection=False)
            scroll = ttk.Scrollbar(frame, orient="vertical", command=listing.yview)
            listing.configure(yscrollcommand=scroll.set)
            listing.pack(side="left", fill="both", expand=True)
            scroll.pack(side="right", fill="y")
            for item in candidates:
                info = item["inspection"]
                names = "、".join(row["name"] for row in info["libraries"][:2]) or "已有图库"
                names = names[:32] + ("…" if len(names) > 32 else "")
                mode = "模型计算开启" if info["modules"]["vision_tagger"] else "模型计算关闭"
                listing.insert(
                    "end",
                    f"{names} · {info['asset_count']} 张图片 · {mode} · 本机地址 {info['port']}",
                )
            listing.selection_set(0)
            location = self.note("")

            def selected_location(_=None):
                if listing.curselection():
                    info = candidates[listing.curselection()[0]]["inspection"]
                    location.configure(text="所选图库资料位置：" + info["data_dir"])

            listing.bind("<<ListboxSelect>>", selected_location)
            selected_location()
            self.button(
                "打开所选图库",
                lambda: (
                    self.select_entry(candidates[listing.curselection()[0]]["entry"], auto_open=True)
                    if listing.curselection()
                    else None
                ),
                primary=True,
            )
        issues = result.get("issues", [])
        if candidates and issues:
            self.note(f"另有 {len(issues)} 条旧启动记录暂不可用，不影响上面已找到的图库；不会自动替你选择。")
        else:
            for issue in issues[:2]:
                self.note(issue.get("message", "部分旧记录暂不可用，可以重新选择。"))
        self.button(
            "开始使用" if not candidates else "建立新的图片库", self.new_library, primary=not candidates
        )
        self.button("从其他位置打开已有图库…", self.choose_existing)
        self.note("已有图库会保留标签、收藏和相册。高级工具只在维护时使用。")

    def choose_existing(self):
        path = filedialog.askdirectory(
            parent=self, title="选择以前保存图库整理记录的资料文件夹（不是原图片目录）"
        )
        if path:
            self.select_path(path)

    def select_path(self, path):
        self.entry = self.inspection = None

        def work():
            entry = self.service.select(path)
            return entry, self.service.inspect(entry)

        def done(value):
            self.entry, self.inspection = value
            self.basic.set(False)
            if self.inspection["state"] == "READY" and not self.inspection["requires_basic_confirmation"]:
                self.open_entry()
            else:
                self.review()

        self.run("正在读取已有图库记录…", work, done)

    def select_entry(self, entry, auto_open=False):
        self.entry = entry
        self.basic.set(False)

        def done(info):
            self.inspection = info
            if auto_open and info["state"] == "READY" and not info["requires_basic_confirmation"]:
                self.open_entry()
            else:
                self.review()

        self.run("正在检查图库…", lambda: self.service.inspect(entry), done)

    def review(self):
        info = self.inspection
        upgrading = info["state"] == "NEEDS_UPGRADE"
        self.clear("这份图库需要更新" if upgrading else "打开你的图库")
        self.status.set(f"找到 {info['asset_count']} 张图片，{info['library_count']} 个图片文件夹。")
        self.note("、".join(row["name"] for row in info["libraries"][:4]) or "已有图库记录")
        if upgrading:
            self.note(
                "为兼容当前软件，需要更新整理记录。软件会先自动创建并完整校验备份，再更新。已有标签、收藏和相册会保留；不会修改原图或重新打标。"
            )
        else:
            self.note("打开后直接进入浏览与整理。不会自动扫描新图片或重新打标。")
        self.note("资料位置：" + info["data_dir"])
        if info["requires_basic_confirmation"]:
            self.note(
                "没有找到原运行设置。你可以明确选择仅浏览已有数据；模型计算保持关闭，原有记录不会删除。"
            )
            check = ttk.Checkbutton(
                self.body, text="仅浏览已有图片与整理记录，不运行模型", variable=self.basic
            )
            check.pack(anchor="w", pady=8)
        open_button = self.button(
            "备份并更新，进入图库" if upgrading else "进入图库",
            lambda: self.open_entry(confirm_upgrade=upgrading),
            primary=True,
        )
        if info["requires_basic_confirmation"]:
            open_button.configure(state="normal" if self.basic.get() else "disabled")
            self.basic_trace = self.basic.trace_add(
                "write",
                lambda *_: (
                    open_button.configure(state="normal" if self.basic.get() else "disabled")
                    if open_button.winfo_exists() and not self.busy
                    else None
                ),
            )
        self.button("返回选择", self.discover)

    def open_entry(self, confirm_upgrade=False):
        if not self.entry or not self.inspection:
            return
        entry, identity, consent = self.entry, self.inspection["identity"], self.basic.get()
        self.run(
            "正在准备打开图库…",
            lambda: self.service.open(
                entry,
                identity,
                confirm_upgrade=confirm_upgrade,
                confirm_basic=consent,
                progress=self.progress_message,
            ),
            self.opened_library,
        )

    def opened_library(self, result):
        self.opened = result
        self.entry = replace(result["entry"], new_library_id=None)
        self.clear("图库已打开")
        self.status.set("日常浏览、打标和整理都在浏览器中完成。")
        self.note("关闭浏览器不会结束后台任务。需要退出软件时，请使用下方的“退出 PVI”。")
        if result.get("backup"):
            self.note("更新前的备份已保留：" + result["backup"])
        self.button("返回图库", self.reopen, primary=True)
        self.button("退出 PVI", self.stop_and_close)
        try:
            launched = self.browser(result["url"])
        except Exception:
            launched = False
        if launched is False:
            self.status.set(
                "图库服务已就绪，但浏览器没有自动打开。请点击“返回图库”重试；也可以安全退出 PVI。"
            )
        elif self.minimize_on_open:
            self.iconify()

    def reopen(self):
        if self.entry:
            self.select_entry(self.entry, auto_open=True)

    def new_library(self):
        self.entry = self.inspection = None
        self.source.set("")
        self.storage.set("")
        self.clear("选择你的图片文件夹")
        self.status.set("只登记原位置，不复制、不移动原图。")
        ttk.Entry(self.body, textvariable=self.source, state="readonly").pack(fill="x", pady=8)
        self.button("选择图片文件夹…", self.choose_source, primary=True)
        self.note("下一步会打开导入确认页。你可以调整范围、是否包含子目录和是否打标；现在不会开始扫描。")
        extra = ttk.Frame(self.body, style="Welcome.TFrame")

        def advanced_storage():
            if not extra.winfo_manager():
                extra.pack(before=continue_button, fill="x", pady=6)

        self.button("更改整理记录的存放位置（可选）", advanced_storage)
        self.note("默认位置用于保存标签、相册和预览，不是原图文件夹。", extra)
        ttk.Entry(extra, textvariable=self.storage, state="readonly").pack(fill="x")
        self.button("选择新的资料存放位置…", self.choose_storage, parent=extra)
        continue_button = self.button("继续到导入确认", self.create_library, primary=True)
        continue_button.configure(state="disabled")
        self.source_trace = self.source.trace_add(
            "write",
            lambda *_: (
                continue_button.configure(state="normal" if self.source.get() else "disabled")
                if continue_button.winfo_exists() and not self.busy
                else None
            ),
        )
        self.button("返回", self.discover)

    def choose_source(self):
        value = filedialog.askdirectory(parent=self, title="选择图片文件夹")
        if value:
            self.source.set(value)

    def choose_storage(self):
        value = filedialog.askdirectory(parent=self, title="选择一个新的空资料目录，不能与图片目录重叠")
        if value:
            self.storage.set(value)

    def create_library(self):
        source, data = self.source.get(), self.storage.get() or None
        if not source:
            self.status.set("请先选择图片文件夹。")
            return

        def created(entry):
            self.select_entry(entry, auto_open=True)

        self.run(
            "正在建立图库记录，不会扫描图片…",
            lambda: self.service.create(source, data_dir=data, progress=self.progress_message),
            created,
        )

    def advanced(self):
        if self.busy:
            return
        from services.desktop.runtime_controller import ROOT

        executable = Path(sys.executable)
        if os.name == "nt":
            executable = executable.with_name("pythonw.exe")
        args = [str(executable), "-m", "services.desktop.main", "--advanced"]
        if self.entry:
            config = self.entry.source_config or self.service.preferences / "profiles" / (
                checksum(self.entry.settings.model_dump(mode="json")) + ".toml"
            )
            if not config.is_file():
                self.status.set(
                    "这份图库尚无已确认的运行设置。请先选择明确的浏览模式；或返回选择页，从高级工具导入原运行设置。"
                )
                return
            args += ["--config", str(config)]
        subprocess.Popen(
            args,
            cwd=ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )

    def stop_and_close(self):
        if not self.entry:
            self.alive = False
            self.destroy()
            return

        def done(_):
            self.alive = False
            self.destroy()

        self.run("正在安全停止后台，请稍候…", lambda: self.service.runtime.stop(self.entry.settings), done)

    def close_window(self):
        if self.busy:
            self.status.set("当前操作尚未结束，请等待结果。")
            return
        if not self.opened and not self.owned_pending():
            self.alive = False
            self.destroy()
        else:
            answer = messagebox.askyesnocancel(
                "退出 PVI", "是否安全停止后台并退出？\n选择“否”会继续后台处理，仅关闭这个窗口。", parent=self
            )
            if answer is True:
                self.stop_and_close()
            elif answer is False:
                self.alive = False
                self.destroy()
