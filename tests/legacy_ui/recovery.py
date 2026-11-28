from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError, uid
from services.desktop.path_recovery import PathRecoveryController


class PathRecoveryPanel(ttk.Frame):
    def __init__(self, parent, settings_getter, run_task, notify):
        super().__init__(parent, padding=12)
        self.settings_getter, self.run_task, self.notify = settings_getter, run_task, notify
        self.rows, self.prepared, self.key = [], None, ""
        self.list_settings = None
        self.generation = 0
        ttk.Label(self, text="路径恢复只更新登记，不移动原图。请先停止服务；排队任务也须先完成或取消。").pack(
            anchor="w"
        )
        ttk.Label(
            self,
            text="全部已登记路径必须同SHA匹配；最多4096条、累计30GiB、120秒。预检丢失需重做，已提交回执可查证。",
        ).pack(anchor="w")
        controls = ttk.Frame(self)
        controls.pack(fill="x", pady=8)
        self.library = ttk.Combobox(controls, state="readonly", width=45)
        self.library.pack(side="left", fill="x", expand=True)
        self.library.bind("<<ComboboxSelected>>", lambda _: self.invalidate())
        ttk.Button(controls, text="读取已登记图库", command=lambda: self.safe(self.refresh)).pack(
            side="left", padx=4
        )
        ttk.Button(controls, text="只读诊断当前根", command=lambda: self.safe(self.diagnose)).pack(
            side="left"
        )
        line = ttk.Frame(self)
        line.pack(fill="x")
        ttk.Label(line, text="目标根目录").pack(side="left")
        self.target = ttk.Entry(line)
        self.target.pack(side="left", fill="x", expand=True, padx=6)
        self.target.bind("<KeyRelease>", lambda _: self.invalidate())
        ttk.Button(line, text="选择目录", command=lambda: self.safe(self.choose)).pack(side="left")
        self.summary = ttk.Label(self, text="尚未预检。根暂不可达不会删除资产、标签或相册。", wraplength=900)
        self.summary.pack(anchor="w", pady=8)
        self.table = ttk.Treeview(self, columns=("path", "state", "reason"), show="headings", height=10)
        for key, title in (("path", "根内相对路径"), ("state", "核验状态"), ("reason", "原因")):
            self.table.heading(key, text=title)
            self.table.column(key, width=280 if key == "path" else 180)
        self.table.pack(fill="both", expand=True)
        actions = ttk.Frame(self)
        actions.pack(before=self.table, fill="x", pady=8)
        ttk.Button(
            actions, text="预检新根（原位置恢复也可选择当前根）", command=lambda: self.safe(self.preview)
        ).pack(side="left")
        self.commit = ttk.Button(
            actions, text="确认更新登记", command=lambda: self.safe(self.apply), state="disabled"
        )
        self.commit.pack(side="left", padx=6)
        ttk.Button(actions, text="查证上次提交", command=lambda: self.safe(self.resolve)).pack(side="left")

    def safe(self, action):
        try:
            action()
        except (PVIError, ValueError, OSError) as exc:
            self.notify(str(exc))

    def controller(self):
        return PathRecoveryController(self.settings_getter())

    def current(self, controller):
        require(
            checksum(controller.settings.model_dump(mode="json"))
            == checksum(self.settings_getter().model_dump(mode="json")),
            "PATH_RECOVERY_SETTINGS_CHANGED",
            "数据目录或配置已改变，请重新读取图库和预检",
        )

    def selected(self):
        require(
            self.list_settings == checksum(self.settings_getter().model_dump(mode="json")),
            "PATH_RECOVERY_SETTINGS_CHANGED",
            "数据目录或配置已改变，请重新读取图库",
        )
        n = self.library.current()
        require(0 <= n < len(self.rows), "LIBRARY_NOT_SELECTED", "请先读取并选择图库")
        return self.rows[n]["library_id"]

    def invalidate(self):
        self.generation += 1
        self.prepared = None
        self.commit.configure(state="disabled")

    def refresh(self):
        c = self.controller()

        def done(rows):
            self.current(c)
            self.list_settings = checksum(c.settings.model_dump(mode="json"))
            self.rows = rows
            self.library["values"] = [f"{r['display_name']} · {r['root']}" for r in rows]
            self.invalidate()
            if rows:
                self.library.current(0)

        self.run_task("读取图库", c.libraries, done)

    def choose(self):
        value = filedialog.askdirectory(parent=self)
        if value:
            self.target.delete(0, "end")
            self.target.insert(0, value)
            self.invalidate()

    def show(self, value):
        self.table.delete(*self.table.get_children())
        rows = value.get("items", [])
        failures = [r for r in rows if r["state"] != "MATCHED"]
        labels = {
            "MATCHED": "内容一致",
            "MISSING": "缺失",
            "CHANGED": "同名内容不同",
            "UNVERIFIED": "无历史内容身份",
            "UNREADABLE": "不可读",
        }
        for row in (failures or rows)[:200]:
            self.table.insert(
                "",
                "end",
                values=(
                    row["relative_path"],
                    labels.get(row["state"], row["state"]),
                    row.get("reason_code", ""),
                ),
            )
        counts = "、".join(f"{labels.get(k, k)} {n}" for k, n in value.get("counts", {}).items())
        self.summary.configure(
            text=f"登记 {value.get('file_count', 0)} 条。{counts} {value.get('reason_code', '')}。表格优先显示冲突，最多200条；不会截断确认范围。"
        )

    def diagnose(self):
        c, identity = self.controller(), self.selected()
        self.invalidate()
        self.run_task("核验当前根目录", lambda: c.diagnose(identity), self.show)

    def preview(self):
        c, identity, target = self.controller(), self.selected(), self.target.get().strip()
        self.invalidate()
        generation = self.generation

        def done(value):
            self.current(c)
            if generation != self.generation:
                self.notify("目标或图库已改变，旧预检已丢弃，请重新预检")
                return
            self.prepared = (c, value)
            self.show(value["mapping"])
            if value["mapping"]["can_apply"]:
                self.commit.configure(state="normal")

        self.run_task("核验目标目录内容", lambda: c.preview(identity, target), done)

    def apply(self):
        if not self.prepared:
            return
        c, value = self.prepared
        try:
            self.current(c)
            require(
                self.selected() == value["snapshot"]["library"]["library_id"]
                and Path(self.target.get().strip()).resolve() == Path(value["mapping"]["target_root"]),
                "PATH_RECOVERY_STALE",
                "目标或图库已改变，请重新预检",
            )
        except PVIError:
            self.invalidate()
            raise
        if not messagebox.askyesno(
            "确认更新登记",
            f"确认更新 {value['mapping']['file_count']} 条已登记路径？\n原登记：{value['snapshot']['library']['root']}\n目标：{value['mapping']['target_root']}\n原图不移动；标签、收藏和相册成员保持。",
            parent=self,
        ):
            return
        self.key = uid()
        self.commit.configure(state="disabled")

        def work():
            c.remember(self.key)
            return c.apply(value, self.key)

        def done(result):
            self.invalidate()
            self.summary.configure(
                text=f"登记已更新，核验 {result['file_count']} 条；操作编号 {result['operation_key']}。请刷新图库或启动服务。"
            )

        self.run_task("提交根目录登记更新", work, done)

    def resolve(self):
        c = self.controller()

        def work():
            key = c.remembered()
            return c.resolve(key) if key else {"state": "NONE"}

        def done(value):
            if value["state"] == "FOUND":
                self.summary.configure(
                    text=f"该操作已保存：{value['result']['root']}，{value['result']['file_count']} 条登记；当前登记请刷新图库核对。"
                )
            else:
                self.summary.configure(
                    text="未找到已保存回执；没有自动重做。请重新预检当前登记与目标，再明确确认。"
                )

        self.run_task("查证路径恢复回执", work, done)
