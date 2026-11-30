"""Immutable prediction artifact storage and verification contracts."""

from pvi_core.vision.adapters.prediction_pack import (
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

__all__ = [
    "FRAME_REF", "MAX_RECORD_BYTES", "PACK_MEMBER", "PACK_REF", "PACK_ROOT", "PredictionPack",
    "PredictionPackReaders", "build_pack", "encode_output", "read_frame",
]
