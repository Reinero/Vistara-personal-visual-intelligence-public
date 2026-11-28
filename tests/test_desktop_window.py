"""Drive the real Tk widgets against temporary data, without opening a browser."""

import os
import subprocess
import sys
import time
from pathlib import Path
from tkinter import ttk

import pytest

from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import Settings
from legacy_ui.advanced import Desktop
from services.desktop.runtime_controller import write_profile


def button(root, text):
    return next(w for w in root.widgets(root) if isinstance(w, ttk.Button) and w.cget("text") == text)


def settle(root):
    deadline = time.monotonic() + 15
    while root.busy and time.monotonic() < deadline:
        root.update()
        time.sleep(0.01)
    assert not root.busy, "Desktop background action must return a visible result"
    root.update_idletasks()


def case_initialize(window):
    root, settings = window
    assert not settings.data_dir.exists()
    button(root, "初始化新目录").invoke()
    settle(root)
    assert (settings.data_dir / "db/pvi.sqlite3").is_file()
    button(root, "保存启动配置").invoke()
    settle(root)
    assert root.config_path.is_file()
    assert root.config_path.parent == root.preferences / "profiles"
    root.saved(root.config_path, opened=True)
    successful = (root.preferences / "last-profile.json").read_bytes()
    root.port.set("18765")
    button(root, "保存启动配置").invoke()
    settle(root)
    assert (root.preferences / "last-profile.json").read_bytes() == successful
    assert "token" not in (root.preferences / "last-profile.json").read_text()
    assert button(root, "完整校验备份")
    assert any("路径" in str(w.cget("text")) for w in root.widgets(root) if isinstance(w, ttk.Label))


def case_errors(window):
    root, _ = window
    root.port.set("invalid")
    button(root, "保存启动配置").invoke()
    assert "invalid" in root.status.get()
    assert not root.busy
    error = PVIError("TEST_VISIBLE", "合成可见错误", 409)
    root.report_callback_exception(type(error), error, None)
    assert "TEST_VISIBLE" in root.status.get()
    assert root.port.get() == "invalid"


def case_busy(window):
    from threading import Event

    root, _ = window
    hold = Event()
    results = []
    root.run_task("合成任务", lambda: hold.wait(5), results.append)
    root.run_task("不能重复", lambda: pytest.fail("No duplicate work"), results.append)
    assert "disabled" in str(button(root, "启动并打开").cget("state"))
    hold.set()
    settle(root)
    assert results == [True]


def case_small_window(window):
    root, _ = window
    root.geometry("800x620")
    root.deiconify()
    notebook = next(w for w in root.widgets(root) if isinstance(w, ttk.Notebook))
    notebook.select(1)
    root.update()
    target = button(root, "清理刚预检的缓存")
    target.focus_force()
    root.update()
    top = target.winfo_rooty() - root.viewport.winfo_rooty()
    assert 0 <= top <= root.viewport.winfo_height() - target.winfo_height()
    assert root.content.winfo_height() > root.viewport.winfo_height()


def case_focus(window):
    root, _ = window
    root.deiconify()
    root.update()
    root.viewport.yview_moveto(0)
    target = button(root, "读取已登记图库")
    before = root.viewport.yview()
    target.focus_force()
    root.update()
    assert root.viewport.yview() == before


def case_failed_start(window):
    root, _ = window
    button(root, "保存启动配置").invoke()
    settle(root)
    previous = root.config_path
    previous_bytes = previous.read_bytes()
    root.port.set("18765")

    def failed(*args):
        raise PVIError("RUNTIME_BUSY", "其他配置的服务仍在运行", 409)

    root.controller.start = failed
    button(root, "启动并打开").invoke()
    settle(root)
    assert root.running_settings is None
    assert str(button(root, "选择已有配置…").cget("state")) == "normal"
    assert "RUNTIME_BUSY" in root.status.get()
    assert root.config_path == previous and previous.read_bytes() == previous_bytes


CASES = [
    "case_initialize",
    "case_errors",
    "case_busy",
    "case_small_window",
    "case_focus",
    "case_failed_start",
]


@pytest.mark.parametrize("case", CASES)
def test_desktop_window(case, tmp_path):
    # The shipped launcher owns one Tcl interpreter per process. Isolate each
    # actual widget run likewise instead of repeatedly recreating Tcl in pytest.
    if os.name != "nt" and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        pytest.skip("Tk display unavailable")
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root))
    result = subprocess.run(
        [sys.executable, __file__, case, str(tmp_path)],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert result.returncode == 0, result.stdout + result.stderr


if __name__ == "__main__":
    case, directory = sys.argv[1:]
    assert case in CASES
    temporary = Path(directory)
    settings = Settings(data_dir=temporary / "data")
    config = write_profile(settings, temporary / "input.toml")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("legacy_ui.advanced.messagebox.askyesno", lambda *a, **k: True)
        patch.setattr("legacy_ui.advanced.webbrowser.open", lambda url: pytest.fail("No browser opened"))
        root = Desktop(config)
        root.withdraw()
        root.preferences = temporary / "launcher"
        try:
            globals()[case]((root, settings))
        finally:
            root.alive = False
            root.destroy()
