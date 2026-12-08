"""Immutable prediction artifact storage and verification contracts."""

from pvi_core.vision.adapters.prediction_pack import (
    DIGEST,
    FRAME_REF,
    MAX_RECORD_BYTES,
    PACK_MEMBER,
    PACK_REF,
    PACK_ROOT,
    PredictionPack,
    PredictionPackReaders,
    build_pack,
    encode_output,
    read_frame,
)
from pvi_core.vision.adapters.prediction_pack import (
    _decompress as decompress_prediction_frame,
)

__all__ = [
    "DIGEST", "decompress_prediction_frame", "FRAME_REF", "MAX_RECORD_BYTES", "PACK_MEMBER", "PACK_REF", "PACK_ROOT", "PredictionPack",
    "PredictionPackReaders", "build_pack", "encode_output", "read_frame",
]
