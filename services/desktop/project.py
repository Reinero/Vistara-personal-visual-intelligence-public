"""Direct project entry: resume the selected store and open its Home."""

import argparse
import hashlib
import json
import os
import webbrowser
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from filelock import FileLock, Timeout

from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import Settings, load_settings
from pvi_core.platform.file_safety import directory_guard, has_link
from services.desktop.source_identity import same_source, source_identity
from services.desktop.model_defaults import installed, with_models
from services.desktop.onboarding import Entry, Onboarding, _small_file
from services.desktop.runtime_controller import initialize, write_profile


@contextmanager
def project_launch_lock(owner, data_dir):
    """Serialize direct Web and Desktop operations for the same selected store."""
    folder = owner.preferences
    folder.mkdir(parents=True, exist_ok=True)
    identity = hashlib.sha256(os.path.normcase(str(data_dir.resolve())).encode()).hexdigest()
    lock = folder / (identity + ".launch.lock")
    try:
        with directory_guard(folder):
            if has_link(lock):
                raise PVIError("CONFIG_PATH_UNSAFE", "项目启动锁位置异常。", 409)
            with FileLock(str(lock), timeout=45):
                yield
    except Timeout as exc:
        raise PVIError("ENTRY_BUSY", "另一个项目窗口正在准备图库。", 409) from exc


@dataclass
class PreparedProject:
    owner: Onboarding
    entry: Entry
    state: dict
    restart_epoch: str | None

    @property
    def requires_upgrade(self):
        return self.state["state"] == "NEEDS_UPGRADE"

    def open(self, *, confirm_upgrade=False, progress=None):
        if self.requires_upgrade and not confirm_upgrade:
            raise PVIError("UPGRADE_CONFIRMATION_REQUIRED", "请先确认备份及升级图库。", 409)
        expected = self.state["identity"]
        with project_launch_lock(self.owner, self.entry.data_dir):
            if self.restart_epoch:
                self.owner._check(self.entry, expected)
                running = self.owner.runtime.probe(self.entry.settings)
                if running and running["status"]["epoch"] == self.restart_epoch:
                    self.owner.runtime.stop(self.entry.settings)
            return self.owner.open(self.entry, expected, confirm_upgrade=confirm_upgrade, progress=progress)



def remembered_config(pointer):
    try:
        record = json.loads(_small_file(pointer, 8192))
        saved = record.get("config") if isinstance(record, dict) else None
        if isinstance(saved, str) and Path(saved).is_absolute() and Path(saved).is_file():
            return Path(saved)
    except (ValueError, OSError, PVIError):
        pass
    from tkinter import filedialog

    selected = filedialog.askopenfilename(
        title="上次图库配置已移动或记录损坏，请选择原图库的配置文件",
        filetypes=[("图库配置", "*.toml"), ("所有文件", "*.*")],
    )
    if not selected:
        raise PVIError("ENTRY_CANCELLED", "已取消选择图库。", 409)
    return Path(selected)


def select_config(config=None):
    pointer = Onboarding().preferences / "last-profile.json"
    config = config or os.environ.get("PVI_CONFIG")
    explicit = bool(config)
    if not config and (pointer.exists() or pointer.is_symlink()):
        config = remembered_config(pointer)
    return (Path(config).absolute() if config else None), explicit


def prepare_project(config=None, *, selection=None, restart=False):
    owner = Onboarding()
    config, explicit = select_config(config) if selection is None else selection
    if not config:
        settings = Settings(modules={"taxonomy": True, "collections": True})
        config = settings.data_dir / "config/local.toml"
        with project_launch_lock(owner, settings.data_dir):
            if not config.exists():
                if not (settings.data_dir / "db/pvi.sqlite3").exists():
                    initialize(settings)
                else:
                    raise ValueError("已有数据库缺少运行配置；请用 --config 指定原项目配置。")
                write_profile(settings, config)
    config = Path(config)
    if explicit:
        settings = load_settings(config)
        with project_launch_lock(owner, settings.data_dir):
            if not (settings.data_dir / "db/pvi.sqlite3").exists():
                initialize(settings)
    entry = owner.select(config)
    if not explicit:
        derived = with_models(entry.settings, installed())
        if derived != entry.settings:
            # Onboarding writes the derived profile only after validating the store and roots.
            entry = replace(
                entry,
                settings=derived,
                source_config=None,
                source_digest=None,
                config_origin="INSTALLED_RUNTIME",
            )
    state = owner.inspect(entry, count_assets=False)
    running = owner.runtime.probe(entry.settings)
    needs_restart = running and (
        restart
        or running["status"].get("project_entry") != "vistara-source-checkpoints-v1"
        or running["status"].get("ui_ticket_version") != 1
        or not same_source(running["status"].get("source"))
        or running["status"].get("config_digest")
        != hashlib.sha256(entry.settings.model_dump_json().encode()).hexdigest()
    )
    if needs_restart and state.get("pending_jobs"):
        raise PVIError("RUNTIME_BUSY", "旧项目的任务仍在运行；任务结束后重新打开项目即可更新界面。", 409)
    return PreparedProject(owner, entry, state, running["status"]["epoch"] if needs_restart else None)


def open_project(config=None, *, browser=webbrowser.open, restart=False):
    prepared = prepare_project(config, restart=restart)
    if prepared.requires_upgrade:
        from tkinter import messagebox

        if not messagebox.askyesno("升级 Vistara-pvi 图库", "打开前需要备份并升级当前数据库。现在继续？"):
            return
        from services.desktop.upgrade_progress import open_with_upgrade_progress

        result = open_with_upgrade_progress(prepared)
    else:
        result = prepared.open()
    if not browser(result["url"]):
        raise RuntimeError("默认浏览器未打开。")
    return result


def main():
    parser = argparse.ArgumentParser(description="打开 Vistara-pvi 本地图库")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--diagnose-source", action="store_true")
    parser.add_argument("--restart", action="store_true", help="安全重启当前图库的后台进程")
    args = parser.parse_args()
    if args.diagnose_source:
        print(json.dumps(source_identity(), ensure_ascii=True))
        return
    try:
        open_project(args.config, restart=args.restart)
    except Exception as exc:
        if isinstance(exc, PVIError) and exc.code == "ENTRY_CANCELLED":
            return
        from tkinter import messagebox

        messagebox.showerror("无法打开 Vistara-pvi", str(exc))
        raise SystemExit(1) from exc
