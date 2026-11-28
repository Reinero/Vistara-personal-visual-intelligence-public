"""Recompute cluster metadata from binary float32 distances, without inference."""

import json
import math
import sys

import numpy as np
from scipy.cluster.hierarchy import linkage
from scipy.spatial.distance import squareform
from sklearn.cluster import HDBSCAN


def main():
    values = np.frombuffer(sys.stdin.buffer.read(), dtype="<f4")
    size = math.isqrt(len(values))
    distances = values.reshape(size, size)
    tree = linkage(squareform(distances), method="complete").tolist()
    density = (
        HDBSCAN(metric="precomputed", min_cluster_size=3, min_samples=2)
        .fit_predict(distances.astype(float))
        .tolist()
    )
    print(json.dumps([tree, density]))


if __name__ == "__main__":
    main()
