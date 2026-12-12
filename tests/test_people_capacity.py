import pytest

from pvi_core.kernel.types import PVIError
from pvi_core.people.capacity import GIB, check_exact_index


def test_legacy_people_index_admits_small_scan():
    check_exact_index(171, 186, sqlite_limit=10**9, available_ram=16 * GIB, free_disk=64 * GIB)


@pytest.mark.parametrize(
    ("before", "after", "ram", "disk", "reason"),
    [
        (0, 15_812, 24, 64, "SQLite"),
        (171, 500, 4, 64, "内存"),
        (171, 500, 24, 8, "磁盘"),
        (171, 2_000_000, 24, 64, "SQLite"),
    ],
)
def test_legacy_people_index_rejects_before_allocation(before, after, ram, disk, reason):
    with pytest.raises(PVIError, match=reason) as exc:
        check_exact_index(before, after, sqlite_limit=10**9, available_ram=ram * GIB, free_disk=disk * GIB)
    assert exc.value.code == "PEOPLE_CAPACITY_EXCEEDED"


def test_bounded_input_cleans_large_snapshot_and_rejects_changed_source(tmp_path, monkeypatch):
    from hashlib import sha256
    from threading import Lock

    import pytest
    from pvi_core.kernel.types import PVIError
    from pvi_core.people import infer
    from pvi_core.assets.raster import DiskRaster

    root = tmp_path / "originals"
    root.mkdir()
    source = root / "source.png"
    source.write_bytes(b"file contents")
    work = tmp_path / "work"
    work.mkdir()
    record = {"normalized_path": str(source), "root": str(root), "size": source.stat().st_size,
              "sha256": sha256(source.read_bytes()).hexdigest()}
    monkeypatch.setattr(infer, "INPUT_MEMORY_BYTES", 4)
    monkeypatch.setattr(infer, "check_staging", lambda *args: None)
    with infer.bounded_input(work, "asset", record, 100, Lock()) as ((raw, _), count, reused, peak):
        assert isinstance(raw, DiskRaster)
        assert count == peak == record["size"] and not reused
        assert raw.path.read_bytes() == source.read_bytes()
    assert not list(work.iterdir())

    source.write_bytes(b"FILE contents")
    with pytest.raises(PVIError) as error:
        with infer.bounded_input(work, "asset", record, 100, Lock()):
            pytest.fail("changed input reached the detector")
    assert error.value.code == "ASSET_CONTENT_CHANGED"
    assert not list(work.iterdir())

def test_detection_switches_under_pressure_and_retries_gpu_failure(monkeypatch):
    from pvi_core.people import detection_device
    ort = pytest.importorskip('onnxruntime')
    from onnxruntime.capi.onnxruntime_pybind11_state import Fail

    models = detection_device.DetectionModels({"device": "cpu"})
    models.enabled = True
    samples = iter(["6000,10", "500,15", "6000,10", "6000,10"])
    monkeypatch.setattr(detection_device.subprocess, "check_output", lambda *a, **kw: next(samples))
    monkeypatch.setattr(models, "load", lambda cuda: [cuda])
    monkeypatch.setattr(ort, "preload_dlls", lambda **kw: None, raising=False)
    assert models.run(lambda cuda: cuda) == (True, True)
    models.next_probe = 0
    assert models.run(lambda cuda: cuda) == (False, False)
    assert models.gpu is None
    models.next_probe = 0
    assert models.run(lambda cuda: cuda) == (True, True)

    calls = []
    def infer(cuda):
        calls.append(cuda)
        if cuda:
            raise Fail("CUDA out of memory")
        return "completed"

    assert models.run(infer) == ("completed", False)
    assert calls == [True, False]
    assert models.gpu is None
