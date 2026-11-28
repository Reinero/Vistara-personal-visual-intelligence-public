"""Declaration-only PixAI validation. No model framework or user code is imported here."""

import hashlib
import json
import math
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import StrictModel
from pvi_core.vision.tagging import FileSpec, Manifest

IMPLEMENTATION = "pixai-9fe10add-local-v1"
RUNTIME_PACKAGES = {"torch", "torchvision", "timm", "transformers", "safetensors", "numpy", "Pillow"}
ARCH_KEYS = {
    "num_classes",
    "img_size",
    "patch_size",
    "in_chans",
    "embed_dim",
    "depth",
    "num_heads",
    "mlp_ratio",
    "qkv_bias",
    "drop_path_rate",
    "norm_layer",
    "act_layer",
    "use_abs_pos",
    "tile_abs_pos",
    "rel_pos_blocks",
    "rel_pos_zero_init",
    "window_size",
    "global_att_blocks",
    "use_rope",
    "rope_pt_size",
    "use_interp_rope",
    "pretrain_img_size",
    "pretrain_use_cls_token",
    "retain_cls_token",
    "dropout",
    "return_interm_layers",
    "init_values",
    "ln_pre",
    "ln_post",
    "bias_patch_embed",
    "use_act_checkpoint",
}


class PixaiPreprocess(StrictModel):
    size: int = Field(ge=32, le=1008)
    layout: Literal["NCHW"] = "NCHW"
    color: Literal["RGB"] = "RGB"
    normalization: Literal["HALF_MEAN_STD"] = "HALF_MEAN_STD"
    alpha: Literal["WHITE"] = "WHITE"
    resize: Literal["TENSOR_BILINEAR_ZERO_PAD"] = "TENSOR_BILINEAR_ZERO_PAD"
    exif: Literal["TRANSPOSE"] = "TRANSPOSE"


class PixaiManifest(Manifest):
    adapter_id: Literal["pixai-local-v1"]
    architecture: FileSpec
    implementation: Literal["pixai-9fe10add-local-v1"] = IMPLEMENTATION
    preprocess: PixaiPreprocess
    output_type: Literal["logits"]
    runtime: Literal["torch-pixai-local-v1"]
    device: Literal["cpu", "cuda:0"]
    dtype: Literal["float32", "bfloat16", "float16"]
    cuda_capability: list[int] | None = None

    @model_validator(mode="after")
    def device_contract(self):
        if self.device == "cpu" and (self.dtype != "float32" or self.cuda_capability is not None):
            raise ValueError("CPU PixAI requires float32 without CUDA capability")
        if self.device == "cuda:0" and (not self.cuda_capability or len(self.cuda_capability) != 2):
            raise ValueError("CUDA requires an explicit compute capability; no silent fallback")
        return self


def architecture_bytes(path):
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(4 * 1024 * 1024 + 1)
    except OSError as exc:
        raise PVIError("PREDICTOR_UNAVAILABLE", "本地模型配置不可用", 503) from exc
    require(len(raw) <= 4 * 1024 * 1024, "MODEL_MANIFEST_INVALID")
    return raw


def read_architecture(raw, manifest, labels):
    require(
        len(raw) <= 4 * 1024 * 1024 and hashlib.sha256(raw).hexdigest() == manifest["architecture"]["sha256"],
        "MODEL_MANIFEST_CHANGED",
    )
    try:
        config = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise PVIError("MODEL_MANIFEST_INVALID", "模型配置不是有效JSON", 422) from exc
    require(isinstance(config, dict) and ARCH_KEYS <= config.keys(), "MODEL_MANIFEST_INVALID")
    for key, maximum in (
        ("num_classes", 100000),
        ("img_size", 1008),
        ("patch_size", 32),
        ("in_chans", 3),
        ("embed_dim", 1024),
        ("depth", 32),
        ("num_heads", 16),
        ("window_size", 24),
        ("pretrain_img_size", 1008),
    ):
        require(type(config[key]) is int and 1 <= config[key] <= maximum, "MODEL_MANIFEST_INVALID")
    require(
        config["in_chans"] == 3
        and config["patch_size"] == 14
        and config["img_size"] == manifest["preprocess"]["size"]
        and config["img_size"] % 14 == 0
        and config["pretrain_img_size"] % 14 == 0
        and config["embed_dim"] % config["num_heads"] == 0
        and (config["embed_dim"] // config["num_heads"]) % 4 == 0,
        "MODEL_MANIFEST_INVALID",
    )
    for key, expected in {
        "norm_layer": "LayerNorm",
        "act_layer": "GELU",
        "use_abs_pos": True,
        "tile_abs_pos": True,
        "rel_pos_blocks": [],
        "use_rope": True,
        "rope_pt_size": None,
        "use_interp_rope": True,
        "pretrain_use_cls_token": True,
        "retain_cls_token": False,
        "return_interm_layers": False,
        "use_act_checkpoint": False,
        "ln_pre": True,
        "ln_post": False,
        "init_values": None,
    }.items():
        require(type(config[key]) is type(expected) and config[key] == expected, "MODEL_MANIFEST_INVALID")
    for key in ("qkv_bias", "rel_pos_zero_init", "bias_patch_embed"):
        require(type(config[key]) is bool, "MODEL_MANIFEST_INVALID")
    for key in ("drop_path_rate", "dropout"):
        require(type(config[key]) in (int, float) and config[key] == 0, "MODEL_MANIFEST_INVALID")
    require(
        type(config["mlp_ratio"]) in (int, float)
        and math.isfinite(config["mlp_ratio"])
        and 1 <= config["mlp_ratio"] <= 4.625,
        "MODEL_MANIFEST_INVALID",
    )
    blocks = config["global_att_blocks"]
    require(
        isinstance(blocks, list)
        and blocks
        and all(type(i) is int and 0 <= i < config["depth"] for i in blocks)
        and blocks == sorted(set(blocks))
        and blocks[-1] == config["depth"] - 1,
        "MODEL_MANIFEST_INVALID",
    )
    require(
        config["num_classes"] == manifest["output_dimension"] == len(labels)
        and config.get("tags") == [r["name"] for r in labels],
        "MODEL_MANIFEST_CHANGED",
    )
    splits = config.get("tags_split")
    require(
        isinstance(splits, list)
        and splits
        and all(
            isinstance(v, list)
            and len(v) == 2
            and v[0] in ("general", "character", "copyright", "style", "meta", "rating")
            and type(v[1]) is int
            and v[1] > 0
            for v in splits
        ),
        "MODEL_MANIFEST_INVALID",
    )
    require(
        len({v[0] for v in splits}) == len(splits) and sum(v[1] for v in splits) == len(labels),
        "MODEL_MANIFEST_INVALID",
    )
    require(
        [cat for cat, count in splits for _ in range(count)] == [r["category"] for r in labels],
        "MODEL_MANIFEST_CHANGED",
    )
    # Do not pass auto_map/custom_pipelines/architectures or arbitrary kwargs to any loader.
    return {key: config[key] for key in ARCH_KEYS}
