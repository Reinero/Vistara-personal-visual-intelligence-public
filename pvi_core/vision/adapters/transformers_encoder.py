import hashlib
import io
import json
from pathlib import Path
from threading import RLock

from pvi_core.kernel.types import PVIError

PREPROCESS_VERSION = "exif-rgb-white-alpha-l2-chinese-cls-v2"


# Model-local manifests are writable by the supplier of the model. Bind the
# inputs used by from_pretrained to the two audited upstream revisions too.
APPROVED_FILES = {
    # OFA-Sys/chinese-clip-vit-base-patch16 @ 36e679e65c2a2fead755ae21162091293ad37834
    "chinese-clip": {
        "config.json": "97850313ab34f4fdeed3a7886b4db8b209a842a48d1cbda079abd071d12c7a2f",
        "preprocessor_config.json": "0e00af244b402c34f92898e2ba68359762ad3788e087b2a0e4d575512f388ea9",
        "pytorch_model.bin": "7b7b583c210c867410bc6bdb8a55fe14eec62999e0a9ea31ff222dc501f9cfbe",
        "vocab.txt": "45bbac6b341c319adc98a532532882e91a9cefc0329aa57bac9ae761c27b291c",
    },
    # google/siglip-base-patch16-224 @ 7fd15f0689c79d79e38b1c2e2e2370a7bf2761ed
    "siglip": {
        "config.json": "cd85b3d28829722820bcb89a2cfbb4160e55fd359249a3044da724166a8d9688",
        "model.safetensors": "2c63cb7d1f2e95ba501893cbb8faeb4ea9a3af295498d35097126228659c2af8",
        "preprocessor_config.json": "d11ccb80f15d358a11bdb070e92e2d889005874b7db15823d5f10d9b2533b14a",
        "special_tokens_map.json": "2b6a1ff67a27e0df9ac0c7d93250fc0d87431c7b366b3d5669217104f9088a26",
        "spiece.model": "1e5036bed065526c3c212dfbe288752391797c4bb1a284aa18c9a0b23fcaf8ec",
        "tokenizer.json": "c6e405cb7c670d56636a9402c81023a55bc6c3c53d89cf02b92f5c5005bfe920",
        "tokenizer_config.json": "d6423dae508cc3a129d22ea443841c111832a1a73125b8f25ea8736951698bcb",
    },
}


def approved_manifest(root):
    manifest = validate_manifest(root)
    if manifest["files"] != APPROVED_FILES[manifest["kind"]]:
        raise PVIError("MODEL_ARTIFACT_INVALID", "Model inputs differ from the approved release", 503)
    return manifest


def validate_manifest(root: Path):
    required = {
        "chinese-clip": {"config.json", "preprocessor_config.json", "vocab.txt", "pytorch_model.bin"},
        "siglip": {
            "config.json",
            "preprocessor_config.json",
            "tokenizer_config.json",
            "tokenizer.json",
            "special_tokens_map.json",
            "spiece.model",
            "model.safetensors",
        },
    }
    try:
        manifest = json.loads((root / "pvi-model.json").read_text(encoding="utf-8"))
        names = required[manifest["kind"]]
        if set(manifest["files"]) != names:
            raise ValueError("Incomplete model manifest")
        # Only the frozen loader inputs may occur beside the manifest. HF download
        # metadata lives in .cache and is never passed as a loader input.
        if {p.name for p in root.iterdir() if p.is_file()} != names | {"pvi-model.json"}:
            raise ValueError("Untracked loader input")
        for name, digest in manifest["files"].items():
            path = root / name
            if path.is_symlink() or file_hash(path) != digest:
                raise ValueError("Checksum mismatch")
        return manifest
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise PVIError("MODEL_ARTIFACT_INVALID", "Local model manifest or checksum is invalid", 503) from exc


def file_hash(path: Path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class TransformersEncoder:
    """Local-only known model families. Never downloads during application inference."""

    def __init__(self, model_path: str, device="cpu", threads=4):
        try:
            import numpy as np
            import torch
            import transformers
        except ImportError as exc:
            raise PVIError("ENCODER_NOT_READY", "Install the vision dependency extra", 503) from exc

        root = Path(model_path).resolve()
        manifest = approved_manifest(root)
        kind = manifest.get("kind")
        if kind not in {"chinese-clip", "siglip"}:
            raise PVIError("ENCODER_UNSUPPORTED", "Unsupported encoder family", 503)
        if device == "cuda" and not torch.cuda.is_available():
            raise PVIError(
                "DEVICE_UNAVAILABLE", "Configured CUDA device is unavailable; choose CPU explicitly", 503
            )
        torch.set_num_threads(threads)
        if kind == "chinese-clip":
            from transformers import ChineseCLIPModel, ChineseCLIPProcessor

            cls, processor_cls = ChineseCLIPModel, ChineseCLIPProcessor
        else:
            from transformers import SiglipModel, SiglipProcessor

            cls, processor_cls = SiglipModel, SiglipProcessor
        self.processor = processor_cls.from_pretrained(
            root, local_files_only=True, trust_remote_code=False, use_fast=False
        )
        self.model = (
            cls.from_pretrained(
                root,
                local_files_only=True,
                trust_remote_code=False,
                weights_only=True,
                use_safetensors=kind == "siglip",
            )
            .to(device)
            .eval()
        )
        identity = {
            "manifest": manifest,
            "preprocess": PREPROCESS_VERSION,
            "transformers": transformers.__version__,
            "torch": torch.__version__,
            "dtype": "float32",
            "device": device,
        }
        self.fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        self.model_path, self.device, self.kind = str(root), device, kind
        self.dimension = int(
            getattr(self.model.config, "projection_dim", self.model.config.vision_config.hidden_size)
        )
        self._torch, self._np, self._lock = torch, np, RLock()

    def _normalize(self, tensor):
        arr = tensor.detach().float().cpu().numpy()
        norms = self._np.linalg.norm(arr, axis=-1, keepdims=True)
        if not self._np.isfinite(arr).all() or (norms <= 0).any():
            raise PVIError("INVALID_EMBEDDING", "Encoder returned invalid vectors", 503)
        return self._np.asarray(arr / norms, dtype=self._np.float32)

    def images(self, images):
        from PIL import Image, ImageOps

        decoded = []
        try:
            for data in images:
                with Image.open(io.BytesIO(data)) as im:
                    im = ImageOps.exif_transpose(im)
                    rgba = im.convert("RGBA")
                    rgb = Image.new("RGB", rgba.size, "white")
                    rgb.paste(rgba, mask=rgba.getchannel("A"))
                    rgba.close()
                    decoded.append(rgb)
            with self._lock, self._torch.inference_mode():
                inputs = self.processor(images=decoded, return_tensors="pt").to(self.device)
                return self._normalize(self.model.get_image_features(**inputs))
        finally:
            for image in decoded:
                image.close()

    def text(self, value):
        with self._lock, self._torch.inference_mode():
            max_length = 64 if self.kind == "siglip" else 52
            raw = self.processor.tokenizer(value, add_special_tokens=True)["input_ids"]
            inputs = self.processor(
                text=[value],
                padding="max_length",
                max_length=max_length,
                truncation=True,
                return_tensors="pt",
            ).to(self.device)
            if self.kind == "chinese-clip":
                # Transformers 4.57 ChineseCLIP get_text_features uses a disabled pooler.
                # Use the same CLS projection as ChineseCLIPModel.forward, not a synthetic substitute.
                outputs = self.model.text_model(**inputs, return_dict=True)
                features = self.model.text_projection(outputs.last_hidden_state[:, 0, :])
            else:
                features = self.model.get_text_features(**inputs)
            return self._normalize(features)[0], len(raw) > max_length
