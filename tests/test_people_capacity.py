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
