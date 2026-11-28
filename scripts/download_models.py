"""Explicit public-weight download. Never reads or uploads library assets."""

import argparse
import hashlib
import json
import os
from pathlib import Path

MODELS = {
    "chinese-clip": (
        "OFA-Sys/chinese-clip-vit-base-patch16",
        "36e679e65c2a2fead755ae21162091293ad37834",
        ["config.json", "preprocessor_config.json", "vocab.txt", "pytorch_model.bin"],
    ),
    "siglip": (
        "google/siglip-base-patch16-224",
        "7fd15f0689c79d79e38b1c2e2e2370a7bf2761ed",
        [
            "config.json",
            "preprocessor_config.json",
            "tokenizer_config.json",
            "tokenizer.json",
            "special_tokens_map.json",
            "spiece.model",
            "model.safetensors",
        ],
    ),
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("model", choices=[*MODELS, "all"])
    args = parser.parse_args()
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    from huggingface_hub import hf_hub_download

    root = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PVI-models"
    for kind in MODELS if args.model == "all" else [args.model]:
        repo, rev, names = MODELS[kind]
        dest = root / kind
        dest.mkdir(parents=True, exist_ok=True)
        files = {}
        for name in names:
            path = Path(hf_hub_download(repo, name, revision=rev, local_dir=dest, token=False))
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
                    digest.update(block)
            files[name] = digest.hexdigest()
        (dest / "pvi-model.json").write_text(
            json.dumps({"kind": kind, "repo_id": repo, "revision": rev, "files": files}, indent=2),
            encoding="utf-8",
        )
        print(f"Ready: {dest}")


if __name__ == "__main__":
    main()
