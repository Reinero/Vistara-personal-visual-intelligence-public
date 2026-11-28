"""Human-facing offline maintenance controls hosted by the desktop launcher."""

import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from services.desktop import maintenance


class MaintenancePanel(ttk.Frame):
    def __init__(self, parent, settings_getter, run_task, notify):
        super().__init__(parent, padding=12)
        self.settings_getter, self.run_task, self.notify = settings_getter, run_task, notify
        self.verified = self.cache_preview = None
        self.backup_path, self.source_path, self.restore_path = (tk.StringVar() for _ in range(3))
        self.summary = tk.StringVar(value="先停止服务，再选择维护操作。所有操作均检查 API 和后台进程锁。")
        self.source_path.trace_add("write", lambda *_: self._invalidate_backup())
        self.columnconfigure(1, weight=1)
        ttk.Label(self, text="离线备份、恢复与缓存维护").grid(
            row=0, column=0, columnspan=3, sticky="w", pady=8
        )
        ttk.Label(
            self,
            text="请先停止服务。备份不含原图或模型权重；恢复不覆盖当前目录，也不会自动切换。",
            wraplength=680,
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=8)
        self._path_row(
            2, "新备份目录", self.backup_path, lambda: self._new_directory(self.backup_path, "备份")
        )
        ttk.Button(self, text="创建备份", command=self._backup).grid(row=3, column=1, sticky="w", pady=8)
        ttk.Button(self, text="备份后升级数据库", command=self._migrate).grid(
            row=3, column=2, sticky="e", pady=8
        )
        self._path_row(4, "已有备份", self.source_path, self._select_backup)
        ttk.Button(self, text="完整校验备份", command=self._verify).grid(row=5, column=1, sticky="w", pady=8)
        self._path_row(
            6, "恢复到新数据目录", self.restore_path, lambda: self._new_directory(self.restore_path, "恢复")
        )
        ttk.Button(self, text="恢复到新目录", command=self._restore).grid(row=7, column=1, sticky="w", pady=8)
        line = ttk.Frame(self)
        line.grid(row=8, column=0, columnspan=3, sticky="w", pady=8)
        ttk.Button(line, text="预检可清理缓存", command=self._preview_cache).pack(side="left", padx=(0, 8))
        ttk.Button(line, text="清理刚预检的缓存", command=self._clean_cache).pack(side="left")
        ttk.Label(
            self,
            text="仅清理可重建显示/模型输入缓存及未引用缩略图；保留原图、预测输出、索引、任务和未知文件。",
            wraplength=680,
        ).grid(row=9, column=0, columnspan=3, sticky="w")
        ttk.Separator(self).grid(row=10, column=0, columnspan=3, sticky="ew", pady=10)
        ttk.Label(self, textvariable=self.summary, wraplength=680, justify="left").grid(
            row=11, column=0, columnspan=3, sticky="w"
        )

    def _path_row(self, row, label, variable, choose):
        ttk.Label(self, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(self, textvariable=variable, width=55).grid(row=row, column=1, sticky="ew", padx=(0, 8))
        ttk.Button(self, text="选择…", command=choose).grid(row=row, column=2)

    def _new_directory(self, variable, kind):
        parent = filedialog.askdirectory(parent=self, title=f"选择{kind}目录的父目录", mustexist=True)
        if not parent:
            return
        name = simpledialog.askstring(
            f"新{kind}目录",
            "输入新目录名称（不要选择已有目录）：",
            parent=self,
            initialvalue=f"PVI-{kind}-{time.strftime('%Y%m%d-%H%M%S')}",
        )
        if not name:
            return
        if name in {".", ".."} or any(c in name for c in "/\\:"):
            messagebox.showerror("目录名称无效", "请仅输入目录名称，不含路径分隔符。", parent=self)
            return
        variable.set(str(Path(parent) / name))

    def _select_backup(self):
        path = filedialog.askdirectory(parent=self, title="选择包含 manifest.json 的备份目录", mustexist=True)
        if path:
            self.source_path.set(path)

    def _invalidate_backup(self):
        self.verified = None

    def _settings(self):
        try:
            return self.settings_getter()
        except Exception as exc:
            self.notify(f"配置无效：{exc}")
            self.summary.set(f"配置无效，未执行维护：{exc}")
            return None

    def _backup(self):
        settings, target = self._settings(), self.backup_path.get().strip()
        if settings is None:
            return
        if not target:
            messagebox.showinfo("选择目录", "请先选择一个尚不存在的备份目录。", parent=self)
            return

        def done(result):
            self.summary.set(
                f"备份已完成并完整校验。\n位置：{result['backup']}\n"
                f"清单版本 {result['format_version']}，数据库 {result['schema']}，"
                f"{result['file_count']} 个工件。\n原图与模型权重需另行保存。"
            )
            self.notify("备份完成并校验通过")

        self.run_task("创建备份", lambda: maintenance.backup(settings, Path(target)), done)

    def _verify(self):
        settings, source = self._settings(), self.source_path.get().strip()
        if settings is None:
            return
        if not source:
            messagebox.showinfo("选择备份", "请先选择已有备份目录。", parent=self)
            return

        def done(result):
            if self.source_path.get().strip() != source:
                return
            self.verified = result
            self.summary.set(
                f"完整校验通过：{result['source']}\n清单版本 {result['format_version']}，"
                f"数据库 {result['schema']}，{result['file_count']} 个工件。可恢复到新目录。"
            )
            self.notify("备份完整校验通过")

        self.run_task("校验备份", lambda: maintenance.verify(settings, Path(source)), done)

    def _restore(self):
        settings = self._settings()
        if settings is None:
            return
        source, target = self.source_path.get().strip(), self.restore_path.get().strip()
        if not self.verified or self.verified["source"] != str(Path(source).absolute().resolve()):
            messagebox.showinfo("先校验备份", "请先对当前选择的备份执行完整校验。", parent=self)
            return
        if not target:
            messagebox.showinfo("选择新目录", "请先选择尚不存在的新数据目录。", parent=self)
            return
        if not messagebox.askyesno(
            "确认恢复到新目录",
            f"从：{source}\n恢复到：{target}\n原目录保持不变，不会自动切换。是否继续？",
            parent=self,
        ):
            return
        digest = self.verified["manifest_checksum"]

        def done(result):
            self.summary.set(
                f"恢复完成：{result['restored']}\n原目录未改动。请在主窗口选择新数据目录再启动，"
                "并核对图库路径；未复制原图或模型权重。"
            )
            self.notify("恢复到新目录完成；当前目录未切换")

        self.run_task(
            "恢复到新目录", lambda: maintenance.restore(settings, Path(source), Path(target), digest), done
        )

    def _preview_cache(self):
        settings = self._settings()
        if settings is None:
            return

        def done(result):
            self.cache_preview = result
            self.summary.set(
                f"缓存预检：{result['file_count']} 个可重建文件，约 {result['byte_count'] / 1024**2:.2f} MiB。\n"
                f"另有 {result['retained_count']} 个引用中/未知/锁文件保留。此步骤尚未删除文件。"
            )
            self.notify("缓存预检完成，等待明确清理")

        self.run_task("预检缓存", lambda: maintenance.preview_cache(settings), done)

    def _clean_cache(self):
        settings = self._settings()
        if settings is None:
            return
        if not self.cache_preview:
            messagebox.showinfo("先预检缓存", "请先预检可清理缓存。", parent=self)
            return
        preview = self.cache_preview
        if not messagebox.askyesno(
            "确认清理可重建缓存",
            f"清理刚预检的 {preview['file_count']} 个文件，"
            f"约 {preview['byte_count'] / 1024**2:.2f} MiB。\n原图和应用事实保留，预览可重建。是否继续？",
            parent=self,
        ):
            return

        def done(result):
            self.cache_preview = None
            self.summary.set(
                f"已清理 {result['deleted']} 个缓存文件，释放约 {result['reclaimed_bytes'] / 1024**2:.2f} MiB。"
                "\n原图、预测输出、索引、任务和未知文件保留。"
            )
            self.notify("可重建缓存清理完成")

        self.run_task(
            "清理缓存", lambda: maintenance.clean_cache(settings, preview["preview_checksum"]), done
        )

    def _migrate(self):
        settings, target = self._settings(), self.backup_path.get().strip()
        if settings is None:
            return
        if not messagebox.askyesno(
            "确认检查与升级数据库",
            "当前版本不做修改；旧版本先备份到上方新目录，再执行升级。失败时保留备份，但不宣称自动回滚。是否继续？",
            parent=self,
        ):
            return

        def done(result):
            if result["already_current"]:
                self.summary.set(f"数据库已是当前版本 {result['schema']}，未执行迁移或重复备份。")
                self.notify("数据库已是当前版本")
            else:
                self.summary.set(
                    f"数据库已从 {result['previous_schema']} 升级至 {result['schema']}。\n"
                    f"升级前备份：{result['backup']}。现在可启动服务。"
                )
                self.notify("数据库升级完成，原版本备份已保留")

        self.run_task(
            "检查与备份后升级", lambda: maintenance.migrate(settings, Path(target) if target else None), done
        )
