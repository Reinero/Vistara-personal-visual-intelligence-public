"""Opt-in worker observation and bounded CUDA allocator stress for G3."""

import json
import os
import time
import traceback
from functools import wraps
from pathlib import Path


def install(path, mode):
    import psutil
    import torch
    from torch.nn import functional as F

    from pvi_core.vision.adapters.pixai_tagger import PixaiTagger

    path = Path(path)
    pid = os.getpid()

    def emit(event, **data):
        with path.open("a", encoding="utf-8") as stream:
            print(json.dumps({"event": event, "ts": time.perf_counter(), "pid": pid, **data}), file=stream)

    process = psutil.Process()
    emit("worker", created=process.create_time(), ppid=process.ppid())
    completed_gpu = 0
    completed_cpu = 0
    capped = False

    def limit(fraction):
        nonlocal capped
        torch.cuda.set_per_process_memory_fraction(fraction, 0)
        capped = True
        emit(
            "cuda_limit",
            fraction=fraction,
            allocated=torch.cuda.memory_allocated(0),
            reserved=torch.cuda.memory_reserved(0),
            total=torch.cuda.get_device_properties(0).total_memory,
        )

    def note_error(exc, stage):
        cause = exc.__cause__
        if isinstance(cause, torch.cuda.OutOfMemoryError):
            emit(
                "native_oom",
                stage=stage,
                type=type(cause).__name__,
                message=str(cause),
                code=getattr(exc, "code", None),
                traceback=traceback.format_tb(cause.__traceback__),
                allocated=torch.cuda.memory_allocated(0),
                reserved=torch.cuda.memory_reserved(0),
                peak=torch.cuda.max_memory_allocated(0),
            )
            if capped and mode != "O3":
                torch.cuda.set_per_process_memory_fraction(1.0, 0)

    original_init = PixaiTagger.__init__
    original_predict = PixaiTagger.predict_with_evidence
    original_close = PixaiTagger.close
    op_counter = 0
    stop_sent = False
    attention_seen = 0
    stop_request = os.fspath(path.parent / "data/runtime/stop.request")

    def observed_predict(self, raw):
        originals = {name: getattr(F, name) for name in ("linear", "conv2d", "scaled_dot_product_attention")}

        def watch(name, original):
            @wraps(original)
            def invoke(*args, **kwargs):
                nonlocal op_counter, stop_sent, attention_seen
                op_counter += 1
                ident = op_counter
                if self.device == "cpu":
                    from threading import get_native_id

                    emit("cpu_op_enter", op=name, op_id=ident, tid=get_native_id())
                    try:
                        return original(*args, **kwargs)
                    finally:
                        emit("cpu_op_exit", op_id=ident)
                if mode == "N1-STOP":
                    if name == "scaled_dot_product_attention":
                        attention_seen += 1
                    # Let the unmodified stream queue earlier layers before measuring.
                    if name != "scaled_dot_product_attention" or attention_seen < 8 or stop_sent:
                        return original(*args, **kwargs)
                marker = torch.cuda.Event()
                if mode == "N1-EXIT":
                    emit("gpu_exit_candidate", op=name, op_id=ident, exit_code=91)
                result = original(*args, **kwargs)
                if not isinstance(result, torch.Tensor) or not result.is_cuda:
                    return result
                marker.record()
                if mode == "N1-EXIT" and not marker.query():
                    os._exit(91)
                if not marker.query():
                    pending = time.perf_counter()
                    if mode == "N1-STOP":
                        stop_sent = True
                        requested = time.perf_counter()
                        descriptor = os.open(stop_request, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
                        try:
                            pending_after = not marker.query()
                        finally:
                            os.close(descriptor)
                        emit("gpu_pending", ts=pending, op=name, op_id=ident)
                        emit(
                            "gpu_stop_requested",
                            op_id=ident,
                            requested=requested,
                            pending_after=pending_after,
                        )
                    else:
                        emit("gpu_pending", ts=pending, op=name, op_id=ident)
                    marker.synchronize()
                    emit("gpu_complete", op_id=ident)
                return result

            return invoke

        try:
            for name, original in originals.items():
                setattr(F, name, watch(name, original))
            return original_predict(self, raw)
        finally:
            for name, original in originals.items():
                setattr(F, name, original)

    @wraps(original_close)
    def close(self):
        try:
            return original_close(self)
        finally:
            if self.device == "cuda:0" and torch.cuda.is_initialized():
                emit(
                    "cuda_closed",
                    allocated=torch.cuda.memory_allocated(0),
                    reserved=torch.cuda.memory_reserved(0),
                )

    @wraps(original_init)
    def init(self, manifest, *args, **kwargs):
        recipe = kwargs.get("execution_recipe") or manifest
        device = recipe["device"]
        emit("load_enter", device=device)
        if mode in {"O1", "O3"} and device == "cuda:0" and not capped:
            limit(0.01)
        try:
            return original_init(self, manifest, *args, **kwargs)
        except Exception as exc:
            note_error(exc, "LOAD")
            raise
        finally:
            emit("load_exit", device=device)

    @wraps(original_predict)
    def predict(self, raw):
        nonlocal completed_gpu, completed_cpu
        device = self.device
        if mode in {"O2", "N2", "N3"} and device == "cuda:0" and completed_gpu == 1 and not capped:
            torch.cuda.empty_cache()
            limit(0.01)
        emit("infer_enter", device=device)
        try:
            if (mode in {"N2", "N3"} and device == "cpu" and completed_cpu >= 1) or (
                mode in {"N1", "N1-EXIT", "N1-STOP"} and completed_gpu >= 1 and device == "cuda:0"
            ):
                value = observed_predict(self, raw)
            else:
                value = original_predict(self, raw)
            if device == "cuda:0":
                completed_gpu += 1
            else:
                completed_cpu += 1
            return value
        except Exception as exc:
            note_error(exc, "INFERENCE")
            raise
        finally:
            emit("infer_exit", device=device)

    PixaiTagger.__init__ = init
    PixaiTagger.predict_with_evidence = predict
    PixaiTagger.close = close
