"""Default user-entry dispatch and advanced offline desktop tools."""

import hashlib
import json
import os
import queue
import threading
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import Settings, load_settings
from pvi_core.platform.file_safety import has_link
from services.desktop.onboarding import load_runtime_config
from services.desktop.runtime_controller import RuntimeController, initialize, remember_profile, write_profile


class Desktop(tk.Tk):
    def __init__(self, config=None):
        super().__init__()
        self.title("PVI · 启动与维护")
        self.geometry("1020x790")
        self.minsize(800, 620)
        shell = ttk.Frame(self)
        shell.pack(fill="both", expand=True)
        self.viewport = tk.Canvas(shell, highlightthickness=0)
        scrollbar = ttk.Scrollbar(shell, orient="vertical", command=self.viewport.yview)
        scrollbar.pack(side="right", fill="y")
        self.viewport.pack(side="left", fill="both", expand=True)
        self.viewport.configure(yscrollcommand=scrollbar.set)
        self.content = ttk.Frame(self.viewport)
        self.content_item = self.viewport.create_window((0, 0), window=self.content, anchor="nw")
        self.content.bind(
            "<Configure>", lambda _: self.viewport.configure(scrollregion=self.viewport.bbox("all"))
        )
        self.viewport.bind("<Configure>", self.resize_content)
        self.bind_all("<MouseWheel>", self.scroll_content)
        self.bind_all("<FocusIn>", self.reveal_focus)
        self.controller = RuntimeController()
        self.events = queue.Queue()
        self.busy, self.alive, self.close_after_stop = False, True, False
        self.running_settings = None
        self.pending_start_settings = None
        self.preferences = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PVI-launcher"
        self.config_path = Path(config) if config else None
        if not self.config_path:
            try:
                pointer = self.preferences / "last-profile.json"
                if has_link(pointer) or pointer.stat().st_size > 8192 or pointer.stat().st_nlink != 1:
                    raise ValueError("Unsafe desktop profile pointer")
                prior = json.loads(pointer.read_text(encoding="utf-8"))
                if (
                    isinstance(prior, dict)
                    and isinstance(prior.get("config"), str)
                    and Path(prior["config"]).is_file()
                ):
                    self.config_path = Path(prior["config"])
            except (OSError, ValueError):
                pass
        try:
            self.base = load_runtime_config(self.config_path) if self.config_path else load_settings()
        except Exception as exc:
            self.base, self.config_path = Settings(), None
            messagebox.showerror("配置无法读取", str(exc), parent=self)
        self.data = tk.StringVar(value=str(self.base.data_dir))
        self.port = tk.StringVar(value=str(self.base.api.port))
        self.config_label = tk.StringVar(value=str(self.config_path or "尚未保存桌面启动配置"))
        self.status = tk.StringVar(value="已有数据直接启动；新目录先初始化。")
        self.modules = {
            k: tk.BooleanVar(value=getattr(self.base.modules, k))
            for k in ("taxonomy", "collections", "vision_tagger")
        }
        header = ttk.Frame(self.content, padding=12)
        header.pack(fill="x")
        ttk.Label(header, text="PVI 日常启动与离线维护", font=("Microsoft YaHei UI", 15)).pack(anchor="w")
        ttk.Label(
            header,
            text="原图只读。关闭浏览器不会停止后台；停止服务后才能更改登记路径或执行维护。",
            wraplength=950,
        ).pack(anchor="w", pady=5)
        self.form = ttk.LabelFrame(self.content, text="启动配置（另存桌面配置，不覆盖导入文件）", padding=10)
        self.form.pack(fill="x", padx=12)
        self.form.columnconfigure(1, weight=1)
        ttk.Label(self.form, text="数据目录").grid(row=0, column=0, sticky="w")
        ttk.Entry(self.form, textvariable=self.data).grid(row=0, column=1, sticky="ew")
        ttk.Button(self.form, text="选择目录", command=self.choose_directory).grid(row=0, column=2, padx=5)
        ttk.Label(self.form, text="本机端口").grid(row=1, column=0, sticky="w")
        ttk.Entry(self.form, textvariable=self.port, width=10).grid(row=1, column=1, sticky="w")
        checks = ttk.Frame(self.form)
        checks.grid(row=2, column=0, columnspan=3, sticky="w", pady=5)
        for key, label in (
            ("taxonomy", "标签读取/纠错"),
            ("collections", "相册"),
            ("vision_tagger", "模型计算（需已登记模型）"),
        ):
            ttk.Checkbutton(checks, text=label, variable=self.modules[key]).pack(side="left", padx=5)
        buttons = ttk.Frame(self.form)
        buttons.grid(row=3, column=0, columnspan=3, sticky="w")
        for label, callback in (
            ("选择已有配置…", self.choose_config),
            ("保存启动配置", self.save),
            ("初始化新目录", self.first_setup),
        ):
            ttk.Button(buttons, text=label, command=callback).pack(side="left", padx=4)
        ttk.Label(self.form, textvariable=self.config_label, wraplength=900).grid(
            row=4, column=0, columnspan=3, sticky="w", pady=4
        )
        controls = ttk.Frame(self.content, padding=12)
        controls.pack(fill="x")
        for label, callback in (
            ("启动并打开", self.start),
            ("打开浏览器", self.open_browser),
            ("刷新运行状态", self.refresh),
            ("停止服务", self.stop),
        ):
            ttk.Button(controls, text=label, command=callback).pack(side="left", padx=4)
        ttk.Label(self.content, textvariable=self.status, wraplength=960).pack(fill="x", padx=16, pady=5)
        notebook = ttk.Notebook(self.content)
        notebook.pack(fill="both", expand=True, padx=12, pady=8)
        from legacy_ui.maintenance_panel import MaintenancePanel
        from legacy_ui.recovery import PathRecoveryPanel

        for title, panel in (("路径诊断与恢复", PathRecoveryPanel), ("备份、恢复与缓存", MaintenancePanel)):
            notebook.add(panel(notebook, self.settings, self.run_task, self.notify), text=title)
        self.protocol("WM_DELETE_WINDOW", self.close_window)
        self.after(100, self.collect)
        self.after(200, self.refresh)

    def resize_content(self, event):
        self.viewport.itemconfigure(self.content_item, width=event.width)
        for widget in self.widgets(self.content):
            if isinstance(widget, ttk.Label) and int(widget.cget("wraplength") or 0) > 0:
                widget.configure(wraplength=max(300, event.width - 60))

    def scroll_content(self, event):
        if event.widget.winfo_toplevel() == self and not isinstance(
            event.widget, (ttk.Treeview, ttk.Combobox)
        ):
            self.viewport.yview_scroll(-int(event.delta / 120), "units")

    def reveal_focus(self, event):
        widget = event.widget
        if (
            not isinstance(widget, (ttk.Button, ttk.Entry, ttk.Checkbutton, ttk.Combobox))
            or widget.winfo_toplevel() != self
        ):
            return
        y = widget.winfo_rooty() - self.content.winfo_rooty()
        top, height = self.viewport.canvasy(0), self.viewport.winfo_height()
        total = max(1, self.content.winfo_height())
        if y < top:
            self.viewport.yview_moveto(max(0, y) / total)
        elif y + widget.winfo_height() > top + height:
            self.viewport.yview_moveto(max(0, y + widget.winfo_height() - height) / total)

    def notify(self, text):
        self.status.set(str(text))

    def report_callback_exception(self, exc_type, exc, traceback):
        message = f"{getattr(exc, 'code', '输入或操作无效')}：{getattr(exc, 'message', str(exc))}"
        if hasattr(self, "status"):
            self.notify(message)
        else:
            messagebox.showerror("操作未完成", message, parent=self)

    def settings(self):
        raw = Path(os.path.expandvars(self.data.get())).expanduser()
        if has_link(raw):
            raise PVIError("DATA_DIRECTORY_UNSAFE", "数据目录不能是链接或重解析点", 409)
        value = self.base.model_dump(mode="json")
        value["data_dir"], value["api"]["port"] = str(raw), int(self.port.get())
        value["modules"].update({key: var.get() for key, var in self.modules.items()})
        return Settings.model_validate(value)

    def selected(self):
        try:
            return self.running_settings or self.settings()
        except Exception as exc:
            self.notify(str(exc))
            return None

    def widgets(self, parent):
        for child in parent.winfo_children():
            yield child
            yield from self.widgets(child)

    def run_task(self, label, work, done):
        if self.busy:
            self.notify("当前操作仍在执行，请等待结果。")
            return
        self.busy = True
        self.notify(label + "…")
        states = []
        for widget in self.widgets(self):
            if isinstance(widget, (ttk.Button, ttk.Entry, ttk.Checkbutton, ttk.Combobox)):
                states.append((widget, str(widget.cget("state"))))
                widget.configure(state="disabled")

        def worker():
            try:
                result, error = work(), None
            except Exception as exc:
                result, error = None, exc
            self.events.put((result, error, done, states))

        threading.Thread(target=worker, daemon=True).start()

    def collect(self):
        try:
            result, error, done, states = self.events.get_nowait()
        except queue.Empty:
            pass
        else:
            self.busy = False
            for widget, state in states:
                if widget.winfo_exists():
                    widget.configure(state=state)
            if error:
                self.close_after_stop = False
                if self.pending_start_settings is not None:
                    if (
                        self.controller.child is not None and self.controller.child.poll() is None
                    ) or getattr(error, "code", "") == "CONFIG_RESTART_REQUIRED":
                        self.running_settings = self.pending_start_settings
                    self.pending_start_settings = None
                self.notify(f"{getattr(error, 'code', '操作失败')}：{getattr(error, 'message', str(error))}")
            else:
                try:
                    self.notify("操作已完成，请查看结果。")
                    done(result)
                except Exception as exc:
                    self.notify(f"结果显示失败，操作可能已完成，请查证：{exc}")
            if self.alive:
                for widget in self.widgets(self.form):
                    if isinstance(widget, (ttk.Button, ttk.Entry, ttk.Checkbutton)):
                        widget.configure(state="disabled" if self.running_settings else "normal")
        if self.alive:
            self.after(100, self.collect)

    def choose_directory(self):
        value = filedialog.askdirectory(parent=self, title="选择独立应用数据目录；不要选择原图库")
        if value:
            self.data.set(value)

    def choose_config(self):
        value = filedialog.askopenfilename(
            parent=self, title="选择已有PVI配置", filetypes=[("TOML配置", "*.toml")]
        )
        if not value:
            return
        try:
            settings = load_runtime_config(Path(value))
            self.base, self.config_path = settings, Path(value)
            self.data.set(str(settings.data_dir))
            self.port.set(str(settings.api.port))
            for key, var in self.modules.items():
                var.set(getattr(settings.modules, key))
            self.config_label.set(value)
        except Exception as exc:
            messagebox.showerror("配置无效", str(exc), parent=self)

    def profile_path(self, settings):
        key = hashlib.sha256(settings.model_dump_json().encode()).hexdigest()[:24]
        return self.preferences / "profiles" / (key + ".toml")

    def saved(self, path, *, opened=False):
        self.config_path = Path(path)
        self.config_label.set(str(path))
        keep_success = False
        pointer = self.preferences / "last-profile.json"
        if not opened:
            try:
                if not has_link(pointer) and pointer.stat().st_size <= 8192 and pointer.stat().st_nlink == 1:
                    prior = json.loads(pointer.read_text(encoding="utf-8"))
                    keep_success = isinstance(prior, dict) and prior.get("opened") is True
            except (OSError, ValueError):
                pass
        if opened or not keep_success:
            remember_profile(self.preferences, path, opened=opened)
        self.notify("启动配置已保存；没有更改原图库或当前服务。")

    def save(self):
        settings = self.selected()
        if settings:
            self.run_task(
                "保存配置", lambda: write_profile(settings, self.profile_path(settings)), self.saved
            )

    def first_setup(self):
        settings = self.selected()
        if settings and messagebox.askyesno(
            "初始化新目录",
            f"只允许新目录或空目录：\n{settings.data_dir}\n\n创建应用数据库，不扫描或修改原图库。",
            parent=self,
        ):
            self.run_task(
                "初始化",
                lambda: initialize(settings),
                lambda r: self.notify("初始化完成，可启动服务。数据库版本：" + r["schema"]),
            )

    def start(self):
        settings = self.selected()
        if not settings:
            return
        path = self.profile_path(settings)
        # Bind a pending child, but do not lock the editor on pre-launch failures.
        self.pending_start_settings = settings

        def work():
            write_profile(settings, path)
            return self.controller.start(path)

        def done(result):
            self.pending_start_settings = None
            self.running_settings = settings
            self.saved(path, opened=True)
            self.show_status(result)
            webbrowser.open(result["url"])

        self.run_task("启动服务", work, done)

    def show_status(self, result):
        if result:
            s = result["status"]
            self.notify(
                f"API 已连接 · 后台{'在线' if s['worker_online'] else '尚未在线'} · 数据目录：{s['data_dir']} · 数据库 {s['schema']}"
            )
        else:
            self.notify("未确认API在线。可能未启动、正在退出或配置不匹配；维护仍需取得独占锁。")

    def refresh(self):
        settings = self.selected()
        if not settings:
            return

        def done(result):
            if result:
                self.running_settings = settings
            self.show_status(result)

        self.run_task("查询运行状态", lambda: self.controller.probe(settings), done)

    def open_browser(self):
        settings = self.selected()
        if not settings:
            return

        def done(result):
            self.show_status(result)
            if result:
                self.running_settings = settings
                webbrowser.open(result["url"])

        self.run_task("核验本机会话", lambda: self.controller.probe(settings), done)

    def stop(self):
        settings = self.selected()
        if not settings:
            return

        def done(result):
            self.running_settings = None
            self.notify("API 与后台进程已停止；可以执行离线维护。")
            if self.close_after_stop:
                self.alive = False
                self.destroy()

        self.run_task("等待服务安全退出", lambda: self.controller.stop(settings), done)

    def close_window(self):
        if self.busy:
            self.notify("操作尚未结束，请等待结果后关闭窗口。")
            return
        if messagebox.askyesno(
            "关闭启动器", "停止服务并关闭窗口？\n选择否可保持服务运行，只关闭此窗口。", parent=self
        ):
            self.close_after_stop = True
            self.stop()
        else:
            self.alive = False
            self.destroy()

