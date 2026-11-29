"""User-journey tests against real Tk widgets and temporary SQLite libraries."""

import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from tkinter import ttk
from types import SimpleNamespace

import pytest
from PIL import Image

from pvi_core.bootstrap.container import build
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import Settings, load_settings
from services.desktop.onboarding import Entry, Onboarding
from services.desktop.runtime_controller import write_profile
from legacy_ui.welcome import Welcome


class Runtime:
    def __init__(self):
        self.calls, self.failure, self.child = [], None, None

    def start(self, config):
        settings = load_settings(config)
        self.calls.append(settings)
        if self.failure:
            raise PVIError(self.failure, "合成启动尚未完成", 409)
        return {"url": f"http://127.0.0.1:{settings.api.port}/session#ticket=synthetic", "status": {}}

    def stop(self, settings):
        self.child = None
        return {"state": "STOPPED"}


def widgets(parent):
    for child in parent.winfo_children():
        yield child
        yield from widgets(child)


def button(window, text):
    return next(w for w in widgets(window) if isinstance(w, ttk.Button) and w.cget("text") == text)


def settle(window):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        window.update()
        if not window.busy and window.events.empty():
            return
        time.sleep(0.01)
    raise AssertionError("The entry did not settle into an actionable user state")


def initialized(folder):
    settings = Settings(data_dir=folder / "data")
    c = build(settings, initialize=True)
    c.store.engine.dispose()
    return settings


def case_first_use(root, flow, runtime, folder, urls):
    originals = folder / "pictures"
    originals.mkdir()
    Image.new("RGB", (10, 12), "navy").save(originals / "example.png")
    before = (originals / "example.png").read_bytes()
    root.discover()
    settle(root)
    button(root, "开始使用").invoke()
    root.source.set(str(originals))
    root.storage.set(str(folder / "data"))
    root.geometry("620x480")
    root.deiconify()
    root.update()
    button(root, "更改整理记录的存放位置（可选）").invoke()
    target = button(root, "继续到导入确认")
    target.focus_force()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        root.update()
        top = target.winfo_rooty() - root.viewport.winfo_rooty()
        if 0 <= top <= root.viewport.winfo_height() - target.winfo_height():
            break
        time.sleep(0.01)
    assert 0 <= top <= root.viewport.winfo_height() - target.winfo_height(), (
        top,
        root.viewport.winfo_height(),
        target.winfo_height(),
        root.viewport.yview(),
        root.body.winfo_height(),
        str(root.focus_get()),
        str(target),
        root.status.get(),
    )
    target.invoke()
    settle(root)
    assert root.opened and "/session#ticket=" in urls[0]
    assert (originals / "example.png").read_bytes() == before
    with sqlite3.connect(folder / "data/db/pvi.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM libraries").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM assets").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    assert not any(isinstance(w, ttk.Button) and w.cget("text") == "初始化新目录" for w in widgets(root))


def case_resume(root, flow, runtime, folder, urls):
    entry = Entry(initialized(folder))
    flow.open(entry, flow.inspect(entry)["identity"])
    runtime.calls.clear()
    root.discover(resume=True)
    settle(root)
    assert len(runtime.calls) == 1 and "/session#ticket=" in urls[0]
    assert root.opened


def case_upgrade(root, flow, runtime, folder, urls):
    from test_entry_independent_review import old_library

    settings, config, originals = old_library(folder)
    before = (originals / "untouched.bin").read_bytes()
    root.select_path(config)
    settle(root)
    assert root.title_text.get() == "这份图库需要更新"
    assert not runtime.calls and not urls
    with sqlite3.connect(settings.data_dir / "db/pvi.sqlite3") as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0017_read_integrity"
    button(root, "备份并更新，进入图库").invoke()
    settle(root)
    assert root.opened and root.opened["backup"]
    assert (Path(root.opened["backup"]) / "manifest.json").is_file()
    assert (originals / "untouched.bin").read_bytes() == before
    assert "/session#ticket=" in urls[0]


def case_upgrade_back(root, flow, runtime, folder, urls):
    from test_entry_independent_review import old_library

    from services.desktop.runtime_controller import remember_profile

    settings, config, _ = old_library(folder)
    remember_profile(flow.preferences, config, opened=True)
    root.discover(resume=True)
    settle(root)
    assert root.title_text.get() == "这份图库需要更新"
    button(root, "返回选择").invoke()
    settle(root)
    assert root.title_text.get() == "选择要打开的图库"
    assert not runtime.calls and not urls


def case_failed_first_open(root, flow, runtime, folder, urls):
    originals = folder / "pictures"
    originals.mkdir()
    runtime.failure = "PORT_UNAVAILABLE"
    root.new_library()
    root.source.set(str(originals))
    root.storage.set(str(folder / "data"))
    button(root, "继续到导入确认").invoke()
    settle(root)
    assert root.entry and root.entry.new_library_id and not root.opened
    identity = root.entry.new_library_id
    runtime.failure = None
    button(root, "重新检查并继续").invoke()
    settle(root)
    assert root.opened and "/session#ticket=" in urls[0]
    with sqlite3.connect(folder / "data/db/pvi.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM libraries").fetchone()[0] == 1


def case_pending_close(root, flow, runtime, folder, urls):
    root.entry = Entry(initialized(folder))
    runtime.child = SimpleNamespace(poll=lambda: None)
    root.failure(PVIError("START_PENDING", "仍在启动", 409))
    assert button(root, "继续等待并打开")
    root.close_window()  # patched Cancel; must not destroy an owned pending child silently
    assert root.alive and runtime.child.poll() is None
    root.discover()
    assert root.entry is not None


def case_failed_candidate(root, flow, runtime, folder, urls):
    from services.desktop.runtime_controller import remember_profile

    settings = initialized(folder)
    profile = write_profile(settings, flow.preferences / "profiles/failed.toml")
    remember_profile(flow.preferences, profile)  # Old advanced Save was not a successful open.
    write_profile(Settings(data_dir=folder / "missing"), flow.preferences / "profiles/stale.toml")
    root.discover(resume=True)
    settle(root)
    assert not runtime.calls and not urls
    assert any(
        isinstance(w, ttk.Label) and "另有 1 条旧启动记录" in str(w.cget("text")) for w in widgets(root)
    )
    button(root, "打开所选图库").invoke()
    settle(root)
    assert root.opened and len(runtime.calls) == 1


def case_pyproject(root, flow, runtime, folder, urls):
    project = folder / "pyproject.toml"
    project.write_text('[project]\nname = "synthetic"\n')
    root.select_path(project)
    settle(root)
    assert "项目依赖文件" in root.status.get()
    assert "pydantic" not in root.status.get()
    assert not runtime.calls and not (flow.preferences / "last-profile.json").exists()


def case_browser_failure(root, flow, runtime, folder, urls):
    settings = initialized(folder)
    root.browser = lambda url: False
    root.select_entry(Entry(settings), auto_open=True)
    settle(root)
    assert root.opened and "浏览器没有自动打开" in root.status.get()
    assert button(root, "返回图库") and button(root, "退出 PVI")


CASES = [
    "case_first_use",
    "case_resume",
    "case_upgrade",
    "case_upgrade_back",
    "case_failed_first_open",
    "case_pending_close",
    "case_failed_candidate",
    "case_pyproject",
    "case_browser_failure",
]


@pytest.mark.parametrize("case", CASES)
def test_welcome_journey(case, tmp_path):
    if os.name != "nt" and not os.environ.get("DISPLAY"):
        pytest.skip("Tk display unavailable")
    repository = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(repository), str(repository / "tests")]))
    result = subprocess.run(
        [sys.executable, __file__, case, str(tmp_path)],
        cwd=repository,
        env=env,
        capture_output=True,
        text=True,
        timeout=50,
    )
    assert result.returncode == 0, result.stdout + result.stderr


if __name__ == "__main__":
    case, directory = sys.argv[1:]
    assert case in CASES
    folder = Path(directory)
    os.environ["LOCALAPPDATA"] = str(folder / "default-home")
    runtime = Runtime()
    flow = Onboarding(folder / "preferences", runtime)
    urls = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("legacy_ui.welcome.messagebox.askyesnocancel", lambda *a, **k: None)
        root = Welcome(flow, browser=urls.append, automatic=False, minimize=False)
        root.withdraw()
        try:
            globals()[case](root, flow, runtime, folder, urls)
        finally:
            root.alive = False
            root.destroy()
