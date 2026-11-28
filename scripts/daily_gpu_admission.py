"""Opt-in RTX 5080 live background-load admission for isolated pilots."""

import time
from datetime import datetime

from scripts.b3d_service_sampler import nvidia_memory

LIVE_RESERVE_MIB = 2048
HARD_STOP_MIB = 12288


def validate_live_reading(reading, expected_uuid, identity=None):
    actual = {key: reading[key] for key in ("name", "uuid", "pci_bus_id")}
    if (
        actual["name"] != "NVIDIA GeForce RTX 5080"
        or actual["uuid"] != expected_uuid
        or (identity is not None and identity != actual)
    ):
        raise RuntimeError("Live preflight device does not match the selected RTX 5080")
    if reading["used_mib"] >= HARD_STOP_MIB:
        raise RuntimeError("GPU is at the hard stop")
    if reading["free_mib"] < LIVE_RESERVE_MIB or reading["used_mib"] + LIVE_RESERVE_MIB >= HARD_STOP_MIB:
        raise RuntimeError("GPU has insufficient live headroom")
    return actual


def live_check(report, point, expected_uuid, health=lambda: None):
    health()
    reading = nvidia_memory() | {
        "wall_time": datetime.now().astimezone().isoformat(),
        "time": time.monotonic(),
    }
    report.setdefault("live_preflight", {})[point] = reading
    report["nvidia_device"] = validate_live_reading(reading, expected_uuid, report.get("nvidia_device"))
    return reading["used_mib"]
