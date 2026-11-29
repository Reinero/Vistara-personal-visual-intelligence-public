"""Direct project entry: resume the selected store and open its Home."""

import argparse
import hashlib
import json
import os
import webbrowser
from dataclasses import replace
from pathlib import Path

from pvi_core.platform.config import Settings, load_settings
from services.desktop.model_defaults import installed, with_models
from services.desktop.onboarding import Onboarding, _small_file
from services.desktop.runtime_controller import initialize, write_profile


def open_project(config=None, *, browser=webbrowser.open):
    owner = Onboarding()
    pointer = owner.preferences / "last-profile.json"
    config = config or os.environ.get("PVI_CONFIG")
    explicit = bool(config)
    if not config and pointer.exists():
        config = json.loads(_small_file(pointer, 8192))["config"]
    if not config:
        settings = Settings(modules={"taxonomy": True, "collections": True})
        config = settings.data_dir / "config/local.toml"
        if not config.exists():
            if not (settings.data_dir / "db/pvi.sqlite3").exists():
                initialize(settings)
            else:
                raise ValueError("已有数据库缺少运行配置；请用 --config 指定原项目配置。")
            write_profile(settings, config)
    config = Path(config)
    if explicit:
        settings = load_settings(config)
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
        running["status"].get("project_entry") != "vistara-source-checkpoints-v1"
        or running["status"].get("config_digest")
        != hashlib.sha256(entry.settings.model_dump_json().encode()).hexdigest()
    )
    if needs_restart and state.get("pending_jobs"):
        raise RuntimeError("旧项目的任务仍在运行；任务结束后重新打开项目即可更新界面。")
    confirm_upgrade = state["state"] == "NEEDS_UPGRADE"
    if confirm_upgrade:
        from tkinter import messagebox

        if not messagebox.askyesno("升级 Vistara-pvi 图库", "打开前需要备份并升级当前数据库。现在继续？"):
            return
    if needs_restart:
        owner.runtime.stop(entry.settings)
        state = owner.inspect(entry, count_assets=False)
    result = owner.open(entry, state["identity"], confirm_upgrade=confirm_upgrade)
    if not browser(result["url"]):
        raise RuntimeError("默认浏览器未打开。")
    return result


def main():
    parser = argparse.ArgumentParser(description="打开 Vistara-pvi 本地图库")
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    try:
        open_project(args.config)
    except Exception as exc:
        from tkinter import messagebox

        messagebox.showerror("无法打开 Vistara-pvi", str(exc))
        raise SystemExit(1) from exc
