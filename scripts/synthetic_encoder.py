"""Browser fixtures ONLY. Never registered by production bootstrap."""

import hashlib
import io

import numpy as np
from PIL import Image


class SyntheticEncoder:
    dimension = 3

    def __init__(self, path):
        self.model_path = str(path)
        self.fingerprint = hashlib.sha256(str(path).encode()).hexdigest()

    def images(self, images):
        vectors = []
        for raw in images:
            with Image.open(io.BytesIO(raw)) as image:
                v = np.asarray(image.convert("RGB")).mean(axis=(0, 1)) + 1
                vectors.append(v / np.linalg.norm(v))
        return np.asarray(vectors, dtype=np.float32)

    def text(self, value):
        return np.asarray([1, 0, 0], dtype=np.float32), False
