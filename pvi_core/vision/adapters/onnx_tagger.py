"""Allowlisted local ONNX adapter; no download, remote code or output reinterpretation."""

import hashlib
from importlib.metadata import version
from pathlib import Path
from time import perf_counter

from PIL import Image, ImageOps

from pvi_core.assets.raster import model_source
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError
from pvi_core.vision.wd_execution import CPU, CUDA, CUDA_OPTIONS, build_wd_recipe, input_runtime_versions


def preprocess_image(raw, p):
    import numpy as np

    size = p["size"]
    with model_source(raw) as (image, _):
        image = ImageOps.exif_transpose(image).convert("RGBA")
        canvas = Image.new("RGBA", image.size, "white")
        canvas.alpha_composite(image)
        image = canvas.convert("RGB")
        side = max(image.size)
        require(side * side <= 40_000_000, "PREDICTION_INPUT_UNSUPPORTED", "方形预处理超过资源预算")
        padded = Image.new("RGB", (side, side), "white")
        padded.paste(image, ((side - image.width) // 2, (side - image.height) // 2))
        arr = np.asarray(padded.resize((size, size), Image.Resampling.BICUBIC), dtype=np.float32)
    if p["color"] == "BGR":
        arr = arr[:, :, ::-1].copy()
    if p["normalization"] in {"UNIT", "IMAGENET"}:
        arr = arr / 255
    if p["normalization"] == "IMAGENET":
        arr = (arr - np.array([0.485, 0.456, 0.406], dtype=np.float32)) / np.array(
            [0.229, 0.224, 0.225], dtype=np.float32
        )
    if p["layout"] == "NCHW":
        arr = arr.transpose(2, 0, 1)
    return arr[None].astype(np.float32)


class OnnxTagger:
    placement = "CPU_ONLY"

    def __init__(self, manifest, input_cache=None, *, strict_cuda=False, execution_recipe=None):
        if strict_cuda and input_cache is not None:
            raise ValueError("Unregistered CUDA recipe cannot use persistent input caching")
        self.input_cache = input_cache
        self.input_evidence = None
        try:
            import onnxruntime as ort
        except ImportError as e:
            raise PVIError("PREDICTOR_UNAVAILABLE", "请安装tagger可选依赖", 503) from e
        if execution_recipe is not None:
            from pvi_core.vision.tagging import content_identity

            self.placement = execution_recipe["placement"]
            expected = build_wd_recipe(manifest, checksum(content_identity(manifest)), self.placement, ort)
            require(execution_recipe == expected, "MODEL_EXECUTION_RECIPE_INVALID")
        require(
            all(
                (ort.__version__ if k == "onnxruntime" and execution_recipe else version(k)) == v
                for k, v in input_runtime_versions(manifest).items()
            ),
            "MODEL_RUNTIME_MISMATCH",
        )
        self.m = manifest
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        try:
            weights = Path(manifest["weights"]["path"]).read_bytes()
        except MemoryError as exc:
            raise PVIError("PREDICTOR_RESOURCE_EXHAUSTED", "WD model bytes exceed available memory", 503) from exc
        require(
            hashlib.sha256(weights).hexdigest() == manifest["weights"]["sha256"], "MODEL_MANIFEST_CHANGED"
        )
        if execution_recipe is not None and self.placement != "CPU_ONLY":
            self.session = self._cuda_session(ort, weights, options)
        elif strict_cuda:
            require(
                "CUDAExecutionProvider" in ort.get_available_providers(), "MODEL_GPU_UNAVAILABLE", status=503
            )
            options.add_session_config_entry("session.disable_cpu_ep_fallback", "1")
            session = ort.InferenceSession(
                weights,
                sess_options=options,
                providers=[("CUDAExecutionProvider", {"device_id": 0})],
                enable_fallback=False,
            )
            session.disable_fallback()
            require(
                session.get_providers()[:1] == ["CUDAExecutionProvider"], "MODEL_GPU_UNAVAILABLE", status=503
            )
            self.session = session
        else:
            try:
                self.session = ort.InferenceSession(
                    weights, sess_options=options, providers=[CPU], enable_fallback=False
                )
            except Exception as exc:
                translate_cpu_allocation_error(exc)
                raise
        inputs = self.session.get_inputs()
        outputs = self.session.get_outputs()
        require(
            len(inputs) == 1 and len(outputs) == 1 and inputs[0].type == "tensor(float)",
            "MODEL_MANIFEST_CHANGED",
        )
        self.input = inputs[0].name

    def _cuda_session(self, ort, weights, options):
        from onnxruntime.capi import _pybind_state as native

        require(CUDA in ort.get_available_providers(), "MODEL_GPU_UNAVAILABLE", status=503)
        options.add_session_config_entry("session.record_ep_graph_assignment_info", "1")
        providers = [(CUDA, CUDA_OPTIONS)]
        if self.placement == "GPU_ONLY":
            options.add_session_config_entry("session.disable_cpu_ep_fallback", "1")
        else:
            providers.append(CPU)
        try:
            session = ort.InferenceSession(
                weights, sess_options=options, providers=providers, enable_fallback=False
            )
        except (native.EPFail, native.Fail, native.RuntimeException) as exc:
            if self.placement == "GPU_ONLY" and "assigned to the default CPU EP" in str(exc):
                raise PVIError("MODEL_GPU_PLACEMENT_UNSUPPORTED", "WD requires CPU graph nodes", 503) from exc
            translate_cuda_error(exc)
            raise
        require(session.get_providers()[:1] == [CUDA], "MODEL_GPU_UNAVAILABLE", status=503)
        placed = {
            subgraph.ep_name
            for subgraph in session.get_provider_graph_assignment_info()
            if subgraph.get_nodes()
        }
        require(CUDA in placed, "MODEL_GPU_UNAVAILABLE", status=503)
        require(
            placed <= ({CUDA} if self.placement == "GPU_ONLY" else {CUDA, CPU}),
            "MODEL_GPU_PLACEMENT_UNSUPPORTED",
            status=503,
        )
        return session

    def predict(self, raw):
        scores, evidence = self.predict_with_evidence(raw)
        self.input_evidence = evidence  # Diagnostic only; workflows use the atomic result.
        return scores

    def predict_with_evidence(self, raw):
        started = perf_counter()
        evidence = None
        if self.input_cache is None:
            array = preprocess_image(raw, self.m["preprocess"])
        else:
            array, evidence = self.input_cache.get_or_prepare(
                raw, self.m, lambda: preprocess_image(raw, self.m["preprocess"])
            )
        prepared = perf_counter()
        if self.placement == "CPU_ONLY":
            try:
                out = self.session.run(None, {self.input: array})[0]
            except Exception as exc:
                translate_cpu_allocation_error(exc)
                raise
        else:
            from onnxruntime.capi import _pybind_state as native

            try:
                out = self.session.run(None, {self.input: array})[0]
            except (native.EPFail, native.Fail, native.RuntimeException) as exc:
                translate_cuda_error(exc)
                raise
        require(out.shape == (1, self.m["output_dimension"]), "PREDICTION_OUTPUT_INVALID")
        self.last_stage_ms = {"decode_prepare_ms": (prepared - started) * 1000,
                              "model_inference_ms": (perf_counter() - prepared) * 1000}
        return [float(v) for v in out[0]], evidence

    def close(self):
        if hasattr(self, "session"):
            del self.session


def translate_cpu_allocation_error(exc):
    if isinstance(exc, MemoryError) or any(
        message in str(exc).lower() for message in ("bad allocation", "bad_alloc", "out of memory")
    ):
        raise PVIError("PREDICTOR_RESOURCE_EXHAUSTED", "WD CPU allocation failed", 503) from exc


def translate_cuda_error(exc):
    from onnxruntime.capi import _pybind_state as native

    message = str(exc).lower()
    if "cuda" not in message:
        return
    if any(text in message for text in ("out of memory", "cuda failure 2:", "cudaerrormemoryallocation")):
        raise PVIError("PREDICTOR_RESOURCE_EXHAUSTED", "WD CUDA allocation failed", 503) from exc
    if isinstance(exc, native.EPFail) or any(
        text in message
        for text in ("failed to load library", "cuda failure 35:", "cuda failure 100:", "cuda failure 101:")
    ):
        raise PVIError("MODEL_GPU_UNAVAILABLE", "WD CUDA provider unavailable", 503) from exc
