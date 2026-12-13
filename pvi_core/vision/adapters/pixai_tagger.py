"""Audited offline PixAI adapter. Local constructor + safetensors only, full logits out."""

import hashlib
import logging
import traceback
from importlib.metadata import version
from pathlib import Path
from time import perf_counter

from PIL import Image, ImageOps

from pvi_core.assets.raster import model_source
from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError
from pvi_core.vision.pixai_contract import architecture_bytes, read_architecture


def preprocess_image(raw, size):
    try:
        return _preprocess_image(raw, size)
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise PVIError("PREDICTION_INPUT_UNSUPPORTED", "无法解码受支持的静态图片", 422) from exc


def _preprocess_image(raw, size):
    import torch
    from torchvision.transforms import functional as tf

    with model_source(raw) as (image, _):
        image = ImageOps.exif_transpose(image).convert("RGBA")
        canvas = Image.new("RGBA", image.size, "white")
        canvas.alpha_composite(image)
        image = canvas.convert("RGB")
        tensor = tf.to_tensor(image)
    h, w = tensor.shape[-2:]
    if h != size or w != size:
        ratio = min(size / h, size / w)
        nh, nw = int(h * ratio), int(w * ratio)
        require(nh >= 1 and nw >= 1, "PREDICTION_INPUT_UNSUPPORTED", "图片长宽比超出受支持范围")
        tensor = tf.resize(tensor, [nh, nw], interpolation=tf.InterpolationMode.BILINEAR, antialias=True)
        dh, dw = size - nh, size - nw
        tensor = tf.pad(tensor, [dw // 2, dh // 2, dw - dw // 2, dh - dh // 2], 0)
    tensor = tf.normalize(tensor, [0.5, 0.5, 0.5], [0.5, 0.5, 0.5])
    require(
        tuple(tensor.shape) == (3, size, size) and bool(torch.isfinite(tensor).all()),
        "PREDICTION_INPUT_UNSUPPORTED",
    )
    return tensor.unsqueeze(0)


class PixaiTagger:
    def __init__(self, manifest, input_cache=None, *, execution_recipe=None):
        self.input_cache = input_cache
        self.input_evidence = None
        try:
            import torch
            from safetensors import SafetensorError
            from safetensors.torch import load

            from pvi_core.vision.adapters.pixai_architecture import ViTDetCls, ViTDetClsConfig
        except ImportError as exc:
            raise PVIError("PREDICTOR_UNAVAILABLE", "请安装固定PixAI运行依赖", 503) from exc
        require(
            all(version(k) == v for k, v in manifest["runtime_versions"].items()), "MODEL_RUNTIME_MISMATCH"
        )
        capability = None
        if execution_recipe is not None:
            from pvi_core.kernel.tag_types import checksum
            from pvi_core.vision.device_policy import build_pixai_recipe
            from pvi_core.vision.tagging import content_identity

            fingerprint = checksum(content_identity(manifest))
            device = "gpu" if execution_recipe["device"] == "cuda:0" else "cpu"
            from pvi_core.kernel.pixai_compat import RUNTIME

            if fingerprint == RUNTIME and device == "gpu":
                from pvi_core.vision.pixai_devices import check_cuda

                capability = execution_recipe["runtime_parameters"].get("compute_capability")
                check_cuda(torch, capability)
            require(
                execution_recipe == build_pixai_recipe(manifest, fingerprint, device, capability=capability),
                "MODEL_EXECUTION_RECIPE_INVALID",
            )
        self.m = manifest
        self.device = execution_recipe["device"] if execution_recipe is not None else manifest["device"]
        dtype = execution_recipe["dtype"] if execution_recipe is not None else manifest["dtype"]
        if self.device.startswith("cuda"):
            unavailable = "MODEL_GPU_UNAVAILABLE" if execution_recipe is not None else "PREDICTOR_UNAVAILABLE"
            require(torch.cuda.is_available(), unavailable, "CUDA不可用", 503)
            require(
                (execution_recipe is not None and capability is not None)
                or list(torch.cuda.get_device_capability(0)) == manifest["cuda_capability"],
                "MODEL_RUNTIME_MISMATCH",
            )
            if dtype == "bfloat16":
                require(torch.cuda.is_bf16_supported(), unavailable, status=503)
        torch.set_num_threads(4)
        raw = architecture_bytes(manifest["architecture"]["path"])
        config = read_architecture(raw, manifest, manifest["label_data"])
        try:
            weights = Path(manifest["weights"]["path"]).read_bytes()
        except OSError as exc:
            raise PVIError("PREDICTOR_UNAVAILABLE", "本地权重不可读", 503) from exc
        require(
            hashlib.sha256(weights).hexdigest() == manifest["weights"]["sha256"], "MODEL_MANIFEST_CHANGED"
        )
        model = state = None
        ready = False
        try:
            state = load(weights)
            model = ViTDetCls(ViTDetClsConfig(**config))
            model.load_state_dict(state, strict=True)
            state = weights = None
            # Module.to(dtype) would destroy complex RoPE frequencies. These methods preserve them.
            if dtype == "float16":
                model.half()
            elif dtype == "bfloat16":
                model.bfloat16()
            self.model = model.to(self.device).eval()
            require(
                all(
                    buffer.is_complex()
                    for name, buffer in self.model.named_buffers()
                    if name.endswith("freqs_cis")
                ),
                "MODEL_MANIFEST_CHANGED",
            )
            self.dtype = next(self.model.parameters()).dtype
            ready = True
        except (ValueError, RuntimeError, SafetensorError) as exc:
            traceback.clear_frames(exc.__traceback__)
            if isinstance(exc, torch.cuda.OutOfMemoryError):
                raise PVIError(
                    "PREDICTOR_RESOURCE_EXHAUSTED", "PixAI显存不足，未回退或保存部分输出", 503
                ) from exc
            raise PVIError("MODEL_MANIFEST_CHANGED", "权重不符合受审计PixAI架构", 409) from exc
        finally:
            if not ready:
                model = state = weights = None
                try:
                    self.close()
                except Exception:
                    logging.getLogger(__name__).exception("Cleanup failed after PixAI construction failure")

    def predict(self, raw):
        scores, evidence = self.predict_with_evidence(raw)
        self.input_evidence = evidence  # Diagnostic only; workflows use the atomic result.
        return scores

    def predict_with_evidence(self, raw):
        import torch

        tensor = output = array = None
        try:
            started = perf_counter()
            evidence = None
            if self.input_cache is None:
                tensor = preprocess_image(raw, self.m["preprocess"]["size"])
            else:
                array, evidence = self.input_cache.get_or_prepare(
                    raw,
                    self.m,
                    lambda: preprocess_image(raw, self.m["preprocess"]["size"]).numpy(),
                )
                tensor = torch.from_numpy(array)
            prepared = perf_counter()
            tensor = tensor.to(device=self.device, dtype=self.dtype)
            with torch.inference_mode():
                output = self.model(tensor)
            require(
                tuple(output.shape) == (1, self.m["output_dimension"]) and bool(torch.isfinite(output).all()),
                "PREDICTION_OUTPUT_INVALID",
            )
            # No sigmoid or threshold here: vision.prepare_output owns the one-time conversion.
            scores = output[0].float().cpu().tolist()
            self.last_stage_ms = {"decode_prepare_ms": (prepared - started) * 1000,
                                  "model_inference_ms": (perf_counter() - prepared) * 1000}
            return scores, evidence
        except torch.cuda.OutOfMemoryError as exc:
            traceback.clear_frames(exc.__traceback__)
            raise PVIError("PREDICTOR_RESOURCE_EXHAUSTED", "PixAI显存不足，未保存部分输出", 503) from exc
        finally:
            tensor = output = array = None

    def close(self):
        import torch

        if hasattr(self, "model"):
            del self.model
        if self.device.startswith("cuda"):
            torch.cuda.empty_cache()
