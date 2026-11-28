"""Opt-in phase observer installed only in benchmark worker processes."""

import json
import os
from functools import wraps
from pathlib import Path
from time import monotonic


def install(path, *, inject_after_gpu=None, cache_trace=False):
    from pvi_core.vision.adapters.onnx_tagger import OnnxTagger
    from pvi_core.vision.adapters.pixai_tagger import PixaiTagger

    gpu_completed = 0
    injected = False

    def observe(original, phase):
        @wraps(original)
        def measured(*args, **kwargs):
            nonlocal gpu_completed, injected
            device = getattr(args[0], "device", None) if phase == "inference" else None
            if (
                inject_after_gpu is not None
                and device == "cuda:0"
                and not injected
                and gpu_completed == inject_after_gpu
            ):
                from pvi_core.kernel.types import PVIError

                injected = True
                emit("injected_gpu_exhaustion")
                raise PVIError("PREDICTOR_RESOURCE_EXHAUSTED", "isolated acceptance injection", 503)
            emit(phase + "_start")
            if inject_after_gpu is not None and device == "cpu":
                emit("cpu_start")
            try:
                value = original(*args, **kwargs)
                if device == "cuda:0":
                    gpu_completed += 1
                return value
            finally:
                emit(phase + "_end")
                if inject_after_gpu is not None and device == "cpu":
                    emit("cpu_end")

        return measured

    def emit(event):
        with Path(path).open("a", encoding="utf-8") as output:
            output.write(f"{monotonic():.9f} {event}\n")

    Path(path).with_name("worker-observer.pid").write_text(str(os.getpid()), encoding="utf-8")
    if cache_trace:
        from pvi_core.vision.adapters.input_cache import ModelInputCache

        prepare = ModelInputCache.get_or_prepare

        @wraps(prepare)
        def track_cache(self, *args, **kwargs):
            value, evidence = prepare(self, *args, **kwargs)
            with Path(path).with_name("model-input-events.jsonl").open("a", encoding="utf-8") as stream:
                print(json.dumps({"status": self.last_status, "evidence": evidence}), file=stream)
            return value, evidence

        ModelInputCache.get_or_prepare = track_cache

    for cls in (OnnxTagger, PixaiTagger):
        cls.__init__ = observe(cls.__init__, "load")
        cls.predict_with_evidence = observe(cls.predict_with_evidence, "inference")
        cls.close = observe(cls.close, "close")
