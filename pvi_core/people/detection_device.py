"""Select an execution provider for the three detection models in a scan subprocess."""

import os
import subprocess
import sys
import time
from pathlib import Path
from threading import Lock

from .ccip import box_detector, deepghs, session


class DetectionModels:
    def __init__(self, config):
        import onnxruntime as ort

        self.config = config
        self.enabled = config.get("device", "auto") != "cpu" and "CUDAExecutionProvider" in ort.get_available_providers()
        self.adapter = os.environ.get("CUDA_VISIBLE_DEVICES", "0").split(",")[0]
        self.gpu = self.cpu = None
        if self.enabled and os.name == "nt":
            # cuDNN loads additional engines on first convolution. The worker
            # runs the base interpreter with this environment on PYTHONPATH.
            libraries = Path(ort.__file__).resolve().parents[1] / "nvidia"
            bins = [str(path) for path in libraries.glob("*/bin") if path.is_dir()]
            if bins:
                os.environ["PATH"] = os.pathsep.join([*bins, os.environ.get("PATH", "")])
        self.saturated_samples = 0
        self.next_probe = 0
        self.lock = Lock()

    def load(self, cuda):
        def make(path):
            return session(path, cuda=cuda)

        face = box_detector(make(self.config["face"]), 0.307)
        detect, embed, _ = deepghs(Path(self.config["weights"]), make_session=make)
        return face, detect, embed

    def available(self):
        now = time.monotonic()
        if now < self.next_probe:
            return self.gpu is not None
        self.next_probe = now + 5
        try:
            result = subprocess.check_output(
                ["nvidia-smi", "-i", self.adapter, "--query-gpu=memory.free,utilization.gpu",
                 "--format=csv,noheader,nounits"], text=True, timeout=2, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            free, busy = map(int, result.strip().split(","))
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
        if self.gpu is None:
            self.saturated_samples = 0
            return free >= 3072 and busy < 90
        # Yield immediately under memory pressure, or after sustained compute
        # saturation rather than a single utilization spike.
        self.saturated_samples = self.saturated_samples + 1 if busy >= 95 else 0
        return free >= 768 and self.saturated_samples < 3

    def run(self, infer):
        import onnxruntime as ort
        from onnxruntime.capi.onnxruntime_pybind11_state import EPFail, Fail, RuntimeException

        with self.lock:
            if self.enabled and self.available():
                try:
                    if self.gpu is None:
                        if hasattr(ort, "preload_dlls"):
                            try:
                                ort.preload_dlls(directory="")
                            except OSError as exc:
                                raise RuntimeError("CUDA runtime libraries unavailable") from exc
                        self.gpu = self.load(True)
                        print("People detection: CUDA", file=sys.stderr, flush=True)
                    result = infer(*self.gpu)
                    return result, True
                except (EPFail, Fail, RuntimeException, RuntimeError, MemoryError) as exc:
                    # Retry the same input with a fresh output buffer on CPU.
                    print(f"People CUDA unavailable: {exc}", file=sys.stderr, flush=True)
                    self.next_probe = time.monotonic() + 60
            if self.gpu is not None:
                self.gpu = None
                print("People detection: CPU fallback", file=sys.stderr, flush=True)
            if self.cpu is None:
                self.cpu = self.load(False)
            cpu = self.cpu
        return infer(*cpu), False
