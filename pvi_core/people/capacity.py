"""Admission control for exact and tiled CCIP indexes."""

import shutil

from pvi_core.kernel.types import PVIError

GIB = 1024**3
DISK_RESERVE = 8 * GIB
RAM_RESERVE = 4 * GIB
WORKING_LIMIT = 12 * GIB
ROW_OVERHEAD = 1024 * 1024
VECTOR_BYTES = 768 * 4
MAX_EDGES = 4_000_000
TILE = 192


def check_graph_index(count, available_ram, free_disk):
    # Bound Python adjacency / heap, old and new vector buffers, normalized
    # features and simultaneous FP32 tile temporaries. Never truncate a cut.
    links = min(MAX_EDGES, count * (count - 1) // 2)
    working = 512 * 1024**2 + 768 * links + count * (5 * VECTOR_BYTES + 16 * TILE)
    temporary = 24 * (links + count) + count * (3 * VECTOR_BYTES + 512)
    if (count > 100_000 or working > min(WORKING_LIMIT, available_ram - RAM_RESERVE)
            or temporary > free_disk - DISK_RESERVE):
        raise PVIError("PEOPLE_CAPACITY_EXCEEDED", "有界聚类资源不足，检测回执已保留。", 409)


def check_exact_index(old_count, count, *, sqlite_limit, available_ram, free_disk):
    """Reserve space for copies made by SQLite, NumPy, ONNX and clustering."""
    old_matrix = 4 * old_count**2
    matrix = 4 * count**2
    # Includes HDBSCAN's float64 copies, linkage, rectangular scores and
    # allocator overhead. This is a conservative estimate, measured separately.
    working = old_matrix + 12 * matrix + 4 * VECTOR_BYTES * count + 512 * 1024**2
    # Staged old/new files, a SQLite write plus WAL/checkpoint coexistence.
    temporary = old_matrix + 4 * matrix + VECTOR_BYTES * (old_count + count)
    if matrix + ROW_OVERHEAD > sqlite_limit:
        reason = f"SQLite 行预算不足（矩阵 {matrix} B，单行限制 {sqlite_limit} B）"
    elif working > min(WORKING_LIMIT, available_ram - RAM_RESERVE):
        reason = f"内存预算不足（工作集估算 {working} B，可用 {available_ram} B）"
    elif temporary > free_disk - DISK_RESERVE:
        reason = f"磁盘预算不足（额外需求估算 {temporary} B，可用 {free_disk} B）"
    else:
        return
    raise PVIError("PEOPLE_CAPACITY_EXCEEDED", f"{reason}。保留已发布人物结果。", 409)


def check_staging(path, bytes_to_write):
    if shutil.disk_usage(path).free < DISK_RESERVE + bytes_to_write:
        raise PVIError("PEOPLE_CAPACITY_EXCEEDED", "人物暂存卷空间不足，保留已发布人物结果。", 409)
