"""Register already-downloaded, revision-checked models for this user's desktop worker."""

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

from .infer import WEIGHTS


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--weights", required=True, type=Path, help="parent of ccip_onnx and anime_person_detection"
    )
    parser.add_argument("--face", required=True, type=Path, help="face_detect_v1.4_s/model.onnx")
    args = parser.parse_args()
    for key, expected in WEIGHTS.items():
        path = args.face if key == "face" else args.weights / key
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                parser.error("模型摘要不符：" + key)
    target = Path(
        os.environ.get("PVI_PEOPLE_CONFIG")
        or Path(os.environ["LOCALAPPDATA"]) / "PVI-models/people/runtime.json"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=target.parent, delete=False) as temp:
        json.dump(
            dict(python=sys.executable, weights=str(args.weights.resolve()), face=str(args.face.resolve())),
            temp,
        )
    os.replace(temp.name, target)
    print(target)


if __name__ == "__main__":
    main()
