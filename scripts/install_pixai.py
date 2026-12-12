"""Optional Windows PixAI setup. The active gallery is never opened here."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.request import Request, urlopen

from filelock import FileLock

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


def preflight(folder):
    if sys.platform != "win32" or sys.maxsize < 2 ** 32 or sys.getwindowsversion().build < 22000:
        raise RuntimeError("此安装组合仅支持 Windows 11 x64。")
    tool = shutil.which("nvidia-smi.exe")
    if not tool:
        raise RuntimeError("未检测到 NVIDIA 驱动。")
    result = subprocess.check_output(
        [tool, "--query-gpu=compute_cap,memory.total,driver_version", "--format=csv,noheader,nounits"],
        text=True, timeout=10,
    )
    capability, memory, driver = [v.strip() for v in result.splitlines()[0].split(",")]
    if capability != "12.0" or int(memory) < 15000 or not re.fullmatch(r"\d+\.\d+", driver):
        raise RuntimeError("当前安装组合要求首块 NVIDIA GPU 的计算能力为 12.0，显存至少 15,000 MiB。")
    if tuple(map(int, driver.split("."))) < (572, 61):
        raise RuntimeError("NVIDIA 驱动版本低于此 CUDA 12.8 组合所需的 572.61。")
    if shutil.disk_usage(folder).free < FREE_BYTES:
        raise RuntimeError("安装 PixAI 需要至少 20 GiB 可用磁盘空间。")


def verify(manifest_path):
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
    model = PixaiTagger(manifest, execution_recipe=build_pixai_recipe(manifest, fp, "gpu"))
    try:
        sample = io.BytesIO()
        Image.new("RGBA", (127, 211), (25, 80, 180, 194)).save(sample, format="PNG")
        if len(model.predict(sample.getvalue())) != manifest["output_dimension"]:
            raise RuntimeError("模型输出数与声明不一致。")
        torch.cuda.synchronize()
    finally:
        model.close()
    return fp


def install():
    folder = model_root()
    folder.mkdir(parents=True, exist_ok=True)
    with FileLock(str(folder / "install.lock"), timeout=0):
        stamp("正在检查环境")
        ready = folder / "ready.json"
        lock = ROOT / "configs/pixai-windows.lock"
        lock_sha = digest(lock)
        if ready.is_file() and json.loads(ready.read_text(encoding="utf-8")).get("lock_sha256") == lock_sha:
            from pvi_core.vision.model_process import managed_pixai
            if not managed_pixai():
                raise RuntimeError("已有的托管登记不完整，已保留其原文件。")
            stamp("已就绪。现有安装已保留。")
            return
        preflight(folder)
        manifest = json.loads((ROOT / "configs/pixai-windows.json").read_text(encoding="utf-8"))
        uv = Path(os.environ["LOCALAPPDATA"]) / "PVI-models/tools/uv-0.8.14/uv.exe"
        if not uv.is_file():
            raise RuntimeError("请先安装 Windows 版 PVI，随后从开始菜单安装 PixAI。")
        stamp("正在准备依赖")
        environment = folder / "runtime"
        python = environment / "Scripts/python.exe"
        env = os.environ.copy()
        for key in ("UV_INDEX", "UV_DEFAULT_INDEX", "UV_INDEX_URL", "UV_EXTRA_INDEX_URL",
                    "VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"):
            env.pop(key, None)
        env["UV_CACHE_DIR"] = str(folder / "cache")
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
        path = folder / "manifest.json"
        atomic_json(path, manifest)
        stamp("正在验证真实 GPU 推理")
        site = environment / "Lib/site-packages"
        paths = [str(ROOT), str(site)]
        import sysconfig
        paths.append(sysconfig.get_path("purelib"))
        result = subprocess.check_output(
            [sys._base_executable, "-I", "-c",
             f"import sys; sys.path[:0]={paths!r}; from scripts.install_pixai import verify; "
             f"from pathlib import Path; print(verify(Path({str(path)!r})))"],
            env=env, text=True,
        )
        fingerprint = result.strip().splitlines()[-1]
        if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
            raise RuntimeError("模型验证未返回有效计算身份。")
        atomic_json(ready, {"fingerprint": fingerprint, "lock_sha256": lock_sha})
        stamp("已就绪。请在 PVI 内选择启用 PixAI。")


def installer_window():
    import queue
    import threading
    import tkinter as tk
    from tkinter import messagebox, ttk

    from pvi_core.platform.process_owner import WindowsOwner

    root = tk.Tk()
    root.title("Vistara-pvi · PixAI 安装")
    root.geometry("570x310")
    root.minsize(510, 280)
    root.columnconfigure(0, weight=1)
    root.rowconfigure(3, weight=1)
    ttk.Label(root, text="安装可选模型 PixAI", padding=(18, 14, 18, 4)).grid(sticky="w")
    ttk.Label(root, text="需要联网。模型约 1.95 GB，运行依赖约 3.5 GB。请预留 20 GiB 磁盘空间。",
              padding=(18, 4), wraplength=510).grid(sticky="w")
    stage = tk.StringVar(value="已就绪" if (model_root() / "ready.json").is_file() else "未安装")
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
        try:
            child = subprocess.Popen(
                [str(Path(sys.executable).with_name("python.exe")), "-u", "-m", "scripts.install_pixai", "--worker"],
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


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        try:
            install()
        except Exception as error:
            stamp("安装失败：" + str(error))
            raise SystemExit(1)
    else:
        installer_window()
