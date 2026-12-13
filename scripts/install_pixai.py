"""Optional Windows PixAI setup. The active gallery is never opened here."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from filelock import FileLock
from pvi_core.vision.pixai_devices import INFER_MIB, DESKTOP_MIB, MIB, query_devices, rejection

ROOT = Path(__file__).resolve().parents[1]
REVISION_URL = "https://huggingface.co/pixai-labs/pixai-tagger-v1.0/resolve/9fe10addf9326e292da8a85a98ea74cd91b41771/"
SIZE = {"architecture": 693918, "weights": 1945425796}
GIB = 1024 ** 3
FREE_BYTES = 20 * GIB


def model_root():
    return Path(os.environ["LOCALAPPDATA"]) / "PVI-models/pixai/pillow13-cu128"


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def atomic_json(path, data):
    temporary = path.with_suffix(".json.part")
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def labels_from_config(raw):
    config = json.loads(raw)
    categories = [category for category, count in config["tags_split"] for _ in range(count)]
    labels = [dict(label_id=str(i), name=name, category=category)
              for i, (name, category) in enumerate(zip(config["tags"], categories, strict=True))]
    return json.dumps(labels, ensure_ascii=False).encode("utf-8")


def receive(path, expected, size):
    if path.is_file() and path.stat().st_size == size and digest(path) == expected:
        return
    partial = path.with_suffix(".part")
    offset = partial.stat().st_size if partial.exists() else 0
    if offset == size and digest(partial) == expected:
        partial.replace(path)
        return
    if offset >= size:
        offset = 0
    block_size = 32 * 1024**2
    received = offset
    while received < size:
        end = min(received + block_size, size) - 1
        headers = {"Range": f"bytes={received}-{end}"} if received or end + 1 < size else {}
        request = Request(REVISION_URL + path.name, headers=headers)
        with urlopen(request, timeout=60) as response:
            resume = response.status == 206
            if resume and response.headers.get("Content-Range") != f"bytes {received}-{end}/{size}":
                raise RuntimeError("下载服务返回了无效的续传范围，请重试。")
            boundary = end + 1 if resume else size
            if not resume:
                received = 0
            with partial.open("ab" if resume and received else "wb") as target:
                while chunk := response.read(512 * 1024):
                    received += len(chunk)
                    if received > boundary:
                        raise RuntimeError("下载大小超出模型声明。")
                    target.write(chunk)
            if received != boundary:
                raise RuntimeError("模型文件未下载完整，重试可继续下载。")
        stamp(f"正在下载 {path.name}，{received / 10**6:.0f} / {size / 10**6:.0f} MB")
    if digest(partial) != expected:
        partial.unlink()
        raise RuntimeError("模型摘要核对失败，请重新下载。")
    partial.replace(path)


def stamp(message):
    print(message, flush=True)


def preflight(folder, *, existing=False):
    if sys.platform != "win32" or sys.maxsize < 2 ** 32 or sys.getwindowsversion().build < 22000:
        raise RuntimeError("此安装组合仅支持 Windows 11 x64。")
    import psutil

    if psutil.virtual_memory().available < 8 * GIB:
        raise RuntimeError("当前可用内存不足，请预留 8 GiB 后重试。")
    if not existing and shutil.disk_usage(folder).free < FREE_BYTES:
        raise RuntimeError("安装 PixAI 需要至少 20 GiB 可用磁盘空间。")


def verify_packages(site, lock):
    from importlib.metadata import distributions
    from urllib.parse import unquote

    def normalize(name):
        return re.sub(r"[-_.]+", "-", name).lower()

    expected = []
    for line in lock.read_text(encoding="utf8").splitlines():
        if line.strip() and not line.startswith("#"):
            name, spec = line.split(" @ ")
            url = spec.split(" --hash=")[0]
            wheel = unquote(url.rsplit("/", 1)[1])
            expected.append((normalize(name), wheel.split("-")[1]))
    actual = [(normalize(d.name), d.version) for d in distributions(path=[str(site)])]
    if not expected or sorted(actual) != sorted(expected):
        raise RuntimeError("独立环境的实际依赖与固定清单不一致，请检查安装版本。")


def verify(manifest_path, capability):
    import io

    import torch
    from PIL import Image
    from pvi_core.kernel.tag_types import checksum
    from pvi_core.vision.adapters.pixai_tagger import PixaiTagger
    from pvi_core.vision.device_policy import build_pixai_recipe
    from pvi_core.vision.pixai_contract import PixaiManifest
    from pvi_core.vision.tagging import content_identity

    manifest = PixaiManifest.model_validate_json(manifest_path.read_text(encoding="utf-8")).model_dump()
    for key in ("architecture", "weights", "labels"):
        manifest[key]["path"] = str(manifest_path.parent / manifest[key]["path"])
    manifest["label_data"] = json.loads(Path(manifest["labels"]["path"]).read_bytes())
    fp = checksum(content_identity(manifest))
    from pvi_core.kernel.pixai_compat import NATIVE, RUNTIME

    recipe = build_pixai_recipe(manifest, fp, "gpu" if capability else "cpu", capability=capability)
    if fp != RUNTIME or checksum(recipe) not in NATIVE:
        raise RuntimeError("此设备没有经过核对的执行配方。")
    model = PixaiTagger(manifest, execution_recipe=recipe)
    try:
        sample = io.BytesIO()
        Image.new("RGBA", (127, 211), (25, 80, 180, 194)).save(sample, format="PNG")
        if capability and torch.cuda.mem_get_info(0)[0] < (INFER_MIB + DESKTOP_MIB) * MIB:
            raise RuntimeError("模型加载后显存余量不足")
        if len(model.predict(sample.getvalue())) != manifest["output_dimension"]:
            raise RuntimeError("模型输出数与声明不一致。")
        if capability:
            torch.cuda.synchronize()
    finally:
        model.close()
    return fp


def install(mode="AUTO", preferred="", *, host_site=None):
    folder = model_root()
    folder.mkdir(parents=True, exist_ok=True)
    with FileLock(str(folder / "install.lock"), timeout=0):
        stamp("正在检查环境")
        ready = folder / "ready.json"
        lock = ROOT / "configs/pixai-windows.lock"
        lock_sha = digest(lock)
        preflight(folder, existing=ready.is_file())
        devices = [] if mode == "CPU_ONLY" else query_devices()
        candidates = []
        for item in sorted(devices, key=lambda d: -d["free"]):
            problem = rejection(item)
            stamp(f"{item['name']} · 空闲 {item['free']} / 总计 {item['total']} MiB · {problem or '待验证'}")
            if not problem and (not preferred or preferred == item["uuid"]):
                candidates.append(item)
        if mode == "GPU_ONLY" and not candidates:
            raise RuntimeError("没有满足条件的 GPU。请检查驱动和显存，或选择 CPU。")
        manifest = json.loads((ROOT / "configs/pixai-windows.json").read_text(encoding="utf-8"))
        uv = Path(os.environ["LOCALAPPDATA"]) / "PVI-models/tools/uv-0.8.14/uv.exe"
        if not uv.is_file():
            raise RuntimeError("请通过 PVI Setup 准备安装依赖后重试。")
        stamp("正在准备依赖")
        environment = folder / "runtime"
        python = environment / "Scripts/python.exe"
        env = os.environ.copy()
        for key in ("UV_INDEX", "UV_DEFAULT_INDEX", "UV_INDEX_URL", "UV_EXTRA_INDEX_URL",
                    "VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"):
            env.pop(key, None)
        env["UV_CACHE_DIR"] = str(folder / "cache")
        path = folder / "manifest.json"
        if ready.is_file():
            # Switching devices must never sync or overwrite the active runtime.
            from pvi_core.kernel.pixai_compat import RUNTIME
            record = json.loads(ready.read_text(encoding="utf8"))
            if (record.get("fingerprint") != RUNTIME or record.get("lock_sha256") != lock_sha
                    or not python.is_file() or json.loads(path.read_bytes()) != manifest):
                raise RuntimeError("已有运行环境与安装包不一致，未覆盖。请先核对安装版本。")
            stamp("正在校验已有环境和模型")
            for key in (*SIZE, "labels"):
                if digest(folder / manifest[key]["path"]) != manifest[key]["sha256"]:
                    raise RuntimeError("已有模型文件校验失败，未覆盖。")
        else:
            if not python.is_file():
                subprocess.run([str(uv), "--no-config", "venv", "--python", sys._base_executable, str(environment)],
                               env=env, check=True)
            subprocess.run([
                str(uv), "--no-config", "pip", "sync", "--python", str(python), "--require-hashes",
                "--only-binary", ":all:", "--index-url", "https://pypi.org/simple",
                str(lock),
            ], env=env, check=True)
            stamp("正在下载模型，可重试续传")
            for key, size in SIZE.items():
                file = manifest[key]
                receive(folder / file["path"], file["sha256"], size)
            stamp("正在校验词表")
            labels = labels_from_config((folder / manifest["architecture"]["path"]).read_bytes())
            if hashlib.sha256(labels).hexdigest() != manifest["labels"]["sha256"]:
                raise RuntimeError("生成的词表摘要与固定声明不一致。")
            (folder / manifest["labels"]["path"]).write_bytes(labels)
            atomic_json(path, manifest)
        verify_packages(environment / "Lib/site-packages", lock)
        import sysconfig
        paths = [str(ROOT), str(environment / "Lib/site-packages"), host_site or sysconfig.get_path("purelib")]

        def probe(device):
            import time
            from pvi_core.platform.process_owner import WindowsOwner

            capability = device["capability"] if device else None
            stamp("正在验证 " + (device["name"] if device else "CPU FP32（约需数十秒）"))
            start = time.monotonic()
            command = [sys._base_executable, "-I", "-c",
                       f"import sys; sys.path[:0]={paths!r}; from scripts.install_pixai import verify; "
                       f"from pathlib import Path; print(verify(Path({str(path)!r}), {capability!r}))"]
            process = subprocess.Popen(command, stdout=subprocess.PIPE, text=True,
                env=env | {"CUDA_VISIBLE_DEVICES": device["uuid"] if device else "-1"})
            try:
                owner = WindowsOwner(process, memory_limit=12 * GIB)
                try:
                    output, _ = process.communicate(timeout=240)
                finally:
                    owner.close()
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
            from pvi_core.kernel.pixai_compat import RUNTIME
            if process.returncode or output.strip().splitlines()[-1:] != [RUNTIME]:
                raise RuntimeError("真实模型自检失败，请检查设备与可用内存。")
            stamp(f"自检通过，加载及单图验证共 {time.monotonic()-start:.1f} 秒")
            return RUNTIME

        selected = None
        for item in candidates:
            try:
                fingerprint = probe(item)
                selected = item
                break
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
                stamp(f"{item['name']} 验证失败：{error}")
        if mode == "GPU_ONLY" and not selected:
            raise RuntimeError("GPU 验证失败，请重试或选择 CPU。")
        policy = "GPU_ONLY"
        if mode != "GPU_ONLY":
            try:
                fingerprint = probe(None)
                policy = "AUTO" if selected else "CPU_ONLY"
            except (RuntimeError, OSError, subprocess.TimeoutExpired):
                if not selected:
                    raise
                stamp("CPU 自检失败，仅启用已验证的 GPU。")
        device = dict(selected or {}, policy=policy)
        atomic_json(ready, {"fingerprint": fingerprint, "lock_sha256": lock_sha, "device": device})
        stamp("已就绪 · " + policy + "，请安全退出并重新打开 PVI。")


def installer_window():
    import queue
    import threading
    import tkinter as tk
    from tkinter import messagebox, ttk

    from pvi_core.platform.process_owner import WindowsOwner

    root = tk.Tk()
    root.title("Vistara-pvi · PixAI 安装")
    root.geometry("630x430")
    root.minsize(510, 280)
    root.columnconfigure(0, weight=1)
    root.rowconfigure(4, weight=1)
    ttk.Label(root, text="安装可选模型 PixAI", padding=(18, 14, 18, 4)).grid(sticky="w")
    ttk.Label(root, text="需 8 GiB 可用内存，GPU 加载预留 4 GiB、推理预留 1 GiB，另留 768 MiB。需要联网。模型约 1.95 GB，运行依赖约 3.5 GB。请预留 20 GiB 磁盘空间。",
              padding=(18, 4), wraplength=510).grid(sticky="w")
    devices = query_devices()
    modes = ["自动选择（验证 GPU 和 CPU）", "CPU 兼容模式 · FP32，单图可能约 20 秒", "NVIDIA GPU 加速"]
    modes.extend(f"{d['name']} · 空闲 {d['free']} / {d['total']} MiB" for d in devices)
    picker = ttk.Combobox(root, values=modes, state="readonly")
    picker.current(0)
    picker.grid(sticky="ew", padx=18, pady=5)
    status = "未安装"
    if (model_root() / "ready.json").is_file():
        try:
            from pvi_core.vision.pixai_devices import selected_device
            from pvi_core.kernel.types import PVIError
            current = selected_device()
            policy = current["policy"]
            picker.current({"AUTO": 0, "CPU_ONLY": 1, "GPU_ONLY": 2}[policy])
            if policy == "GPU_ONLY":
                for index, item in enumerate(devices, 3):
                    if item["uuid"] == current["uuid"]:
                        picker.current(index)
            status = f"上次自检通过 · {policy} {current.get('name', '')}"
        except PVIError:
            status = "请重新自检"
    stage = tk.StringVar(value=status)
    ttk.Label(root, textvariable=stage, padding=(18, 7)).grid(sticky="w")
    log = tk.Text(root, height=7, state="disabled")
    log.grid(padx=18, pady=5, sticky="nsew")
    bar = ttk.Frame(root, padding=(18, 10))
    bar.grid(sticky="e")
    events = queue.Queue()
    child = None
    owner = None
    cancelled = False

    def collect(process):
        for line in process.stdout:
            events.put(line.rstrip())
        events.put(process.wait())

    def start():
        nonlocal child, owner, cancelled
        cancelled = False
        stage.set("正在检查环境")
        index = picker.current()
        mode = "AUTO" if index == 0 else "CPU_ONLY" if index == 1 else "GPU_ONLY"
        preferred = devices[index - 3]["uuid"] if index >= 3 else ""
        try:
            child = subprocess.Popen(
                [str(Path(sys.executable).with_name("python.exe")), "-u", "-m", "scripts.install_pixai", "--worker", mode, preferred],
                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                encoding="utf-8", env=os.environ | {"PYTHONIOENCODING": "utf-8"},
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except OSError as error:
            child = None
            stage.set("无法启动安装，可重试")
            messagebox.showerror("PixAI 安装", str(error))
            return
        try:
            owner = WindowsOwner(child)
        except OSError:
            child.kill()
            child.wait()
            child = None
            stage.set("无法启动受控安装，请重试")
            return
        picker.config(state="disabled")
        begin.config(state="disabled")
        stop.config(text="取消")
        threading.Thread(target=collect, args=(child,), daemon=True).start()

    def close():
        nonlocal cancelled
        if child is None:
            root.destroy()
        elif messagebox.askyesno("取消安装", "已下载的模型分片可在下次安装时继续使用。"):
            cancelled = True
            owner.close()

    def refresh():
        nonlocal child, owner
        while not events.empty():
            event = events.get()
            if isinstance(event, int):
                if not cancelled:
                    owner.close()
                stage.set("已取消，可重试" if cancelled else "已就绪" if event == 0 else "安装失败，可重试")
                child = owner = None
                picker.config(state="readonly")
                begin.config(state="normal", text="重试" if cancelled or event else "检查")
                stop.config(text="关闭")
                continue
            if event.startswith(("正在", "已就绪")):
                stage.set(event)
            log.config(state="normal")
            log.insert("end", event + "\n")
            log.see("end")
            log.config(state="disabled")
        root.after(150, refresh)

    begin = ttk.Button(bar, text="安装 PixAI", command=start)
    begin.pack(side="left", padx=5)
    stop = ttk.Button(bar, text="关闭", command=close)
    stop.pack(side="left", padx=5)
    root.protocol("WM_DELETE_WINDOW", close)
    refresh()
    root.mainloop()


def supervised_install(mode, preferred, cancel_path, parent_pid):
    """Own the installer tree until it finishes or the wizard cancels."""
    import ctypes as c
    import sysconfig
    from ctypes import wintypes as w

    from pvi_core.platform.process_owner import WindowsOwner

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
    kernel.OpenProcess.restype = w.HANDLE
    kernel.WaitForSingleObject.argtypes = (w.HANDLE, w.DWORD)
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    parent = kernel.OpenProcess(0x00100000, False, int(parent_pid))  # SYNCHRONIZE
    if not parent:
        raise c.WinError(c.get_last_error())
    stop = Path(cancel_path)
    paths = [str(ROOT), sysconfig.get_path("purelib")]
    try:
        child = subprocess.Popen(
            [sys._base_executable, "-I", "-u", "-c",
             f"import sys; sys.path[:0]={paths!r}; from scripts.install_pixai import worker; worker({paths[1]!r})",
             mode, "" if preferred == "auto" else preferred],
            stdin=subprocess.PIPE,
        )
        try:
            owner = WindowsOwner(child)
            try:
                # No installer work may start before the job owns its lifetime.
                child.stdin.write(b"go\n")
                child.stdin.close()
                while child.poll() is None:
                    if stop.exists() or kernel.WaitForSingleObject(parent, 200) != 258:
                        return 2
                return child.returncode
            finally:
                owner.close()
        finally:
            if child.poll() is None:
                child.kill()
            child.wait()
    finally:
        kernel.CloseHandle(parent)


def worker(host_site):
    if sys.stdin.buffer.readline() == b"go\n":
        run_install(*sys.argv[1:], host_site=host_site)


def run_install(*args, **kwargs):
    try:
        install(*args, **kwargs)
    except subprocess.CalledProcessError:
        stamp("安装失败：依赖准备未完成。请检查网络与可用磁盘，重试将复用已下载的文件。")
        raise SystemExit(1)
    except (URLError, TimeoutError):
        stamp("安装失败：暂时无法下载 PixAI 模型。请检查网络后重试，或跳过 PixAI。")
        raise SystemExit(1)
    except Exception as error:
        stamp("安装失败：" + str(error))
        raise SystemExit(1)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--supervise"]:
        raise SystemExit(supervised_install(*sys.argv[2:]))
    if sys.argv[1:2] == ["--worker"]:
        run_install(*sys.argv[2:])
    else:
        installer_window()
