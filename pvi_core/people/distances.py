"""Exact distances backed by an existing square and append-only lower rows."""

import json
import math
import sqlite3
from array import array
from contextlib import closing, nullcontext

from pvi_core.kernel.types import PVIError


def graph_metadata(tx):
    raw = tx.connection.exec_driver_sql("SELECT value FROM app_state WHERE name='people_graph_v1'").scalar()
    return json.loads(raw) if raw else None


def validate_partition(tree, density, count):
    """Validate leaf coverage, merge order and cluster membership before publication."""
    if len(density) != count or any(type(v) is not int or not -1 <= v < count for v in density):
        raise invalid()
    sizes = dict.fromkeys(range(count), 1)
    last = 0
    for parent, merge in enumerate(tree, count):
        if not isinstance(merge, list) or len(merge) != 4:
            raise invalid()
        a, b, distance, size = merge
        if (type(a) is not int or type(b) is not int or a == b or a not in sizes or b not in sizes
                or type(distance) not in (int, float) or not last <= distance <= 1
                or size != sizes[a] + sizes[b]):
            raise invalid()
        sizes[parent] = sizes.pop(a) + sizes.pop(b)
        last = distance


def layout(tx):
    return distance_layout(tx.connection.connection.driver_connection)


def distance_layout(db):
    row = db.execute("""
        SELECT CASE WHEN length(i.distances)>0 THEN 'people_index' ELSE 'people_distance_base' END,
               coalesce(nullif(length(i.distances),0),length(b.distances),0),
               (SELECT min(position) FROM people_distance_rows), (SELECT max(position) FROM people_distance_rows)
        FROM people_index i LEFT JOIN people_distance_base b USING(singleton)
        WHERE typeof(i.distances)='blob' AND (b.singleton IS NULL OR typeof(b.distances)='blob')
    """).fetchone()
    if row is None:
        raise invalid()
    table, size, first, last = row
    width = math.isqrt(size // 4)
    if size != 4 * width**2 or (first is not None and first != width):
        raise invalid()
    return table, width, width if last is None else last + 1


def observation_layout(db):
    """The highest allocated position and number of observations still present."""
    return db.execute(
        "SELECT coalesce(max(position) + 1, 0), count(*) FROM people_faces"
    ).fetchone()


def invalid():
    return PVIError("PEOPLE_INDEX_INVALID", "人物距离数据与观测数不一致。", 409)


def read_square(db, table, base, extent, matrix, *, stride=None):
    stride = extent if stride is None else stride
    if base:
        with closing(db.blobopen(table, "distances", 1, readonly=True)) as blob:
            for row in range(base):
                start = row * stride
                matrix[start:start + base] = row_values(blob.read(4 * base), base)
    rows = db.execute("SELECT position,distances FROM people_distance_rows ORDER BY position")
    next_position = base
    for expected, (position, raw) in enumerate(rows, start=base):
        if position != expected or position >= extent:
            raise invalid()
        values = row_values(raw, position + 1)
        start = position * stride
        matrix[start:start + position + 1] = values
        matrix[position:start:stride] = values[:-1]
        next_position = position + 1
    if next_position != extent:
        raise invalid()


def load_square(tx, extent):
    table, base, width = layout(tx)
    if width != extent:
        raise invalid()
    matrix = array("f", [0]) * (extent * extent)
    read_square(tx.connection.connection.driver_connection, table, base, extent, matrix)
    return matrix


def row_values(raw, width):
    values = array("f")
    if not isinstance(raw, bytes) or len(raw) != 4 * width:
        raise invalid()
    values.frombytes(raw)
    return values


def group_portrait(tx, table, base, faces, positions):
    db = tx.connection.connection.driver_connection
    scores = [0.0] * len(faces)
    base_members = [(index, pos) for index, pos in enumerate(positions) if pos < base]
    base_reader = closing(db.blobopen(table, "distances", 1, readonly=True)) if base_members else nullcontext()
    with base_reader as blob:
        for index, pos in base_members:
            blob.seek(4 * pos * base)
            row = row_values(blob.read(4 * base), base)
            scores[index] = sum(row[other] for _, other in base_members)
        for index, pos in sorted(enumerate(positions), key=lambda entry: entry[1]):
            if pos < base:
                continue
            row = appended_row(db, pos)
            for other, column in enumerate(positions):
                if column < pos:
                    scores[index] += row[column]
                    scores[other] += row[column]
            scores[index] += row[pos]

        best = min(range(len(faces)), key=lambda index: (scores[index], faces[index]))
        pos = positions[best]
        if pos < base:
            blob.seek(4 * pos * base)
            row = row_values(blob.read(4 * base), base)
        else:
            row = appended_row(db, pos)
        values = [
            row[column] if column < len(row) else appended_row(db, column)[pos]
            for column in positions
        ]
    return faces[best], values


def appended_row(db, pos):
    raw = db.execute("SELECT distances FROM people_distance_rows WHERE position=?", (pos,)).fetchone()
    if raw is None:
        raise invalid()
    return row_values(raw[0], pos + 1)


def replace_square(tx, distances, extent):
    db = tx.connection
    db.exec_driver_sql("DELETE FROM people_distance_rows")
    db.exec_driver_sql("DELETE FROM people_distance_base")
    db.exec_driver_sql("UPDATE people_index SET distances=X''")
    for row in range(extent):
        start = row * extent
        db.exec_driver_sql("INSERT INTO people_distance_rows VALUES(?,?)",
                           (row, distances[start:start + row + 1].tobytes()))


def validate_distance_backup(database_path):
    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            version = db.execute("SELECT version_num FROM alembic_version").fetchone()[0]
            if int(version.split("_", 1)[0]) < 46:
                return
            _, base, extent = distance_layout(db)
            count, bad_rows = db.execute(
                "SELECT count(*), count(*) FILTER (WHERE typeof(distances) != 'blob' "
                "OR length(distances) != 4 * (position + 1)) "
                "FROM people_distance_rows"
            ).fetchone()
            if count != extent - base or bad_rows:
                raise ValueError("incomplete distance rows")
            # Density is published with the exact matrix, even when newer faces
            # are covered only by the active candidate index.
            density_type, published = db.execute(
                "SELECT json_type(density), json_array_length(density) FROM people_index"
            ).fetchone()
            graph = db.execute("SELECT value FROM app_state WHERE name='people_graph_v1'").fetchone()
            if graph:
                if (json.loads(graph[0])["count"] != observation_layout(db)[1]
                        or published != observation_layout(db)[1] or density_type != "array"
                        or not db.execute("SELECT 1 FROM app_state WHERE name='people_ann_active'").fetchone()):
                    raise ValueError("incomplete bounded people index")
                tree, labels = db.execute("SELECT tree,density FROM people_index").fetchone()
                validate_partition(json.loads(tree), json.loads(labels), published)
                return
            if density_type != "array" or published != extent:
                raise ValueError("distance rows do not cover the published index")
            observed, face_count = observation_layout(db)
            candidate = db.execute("SELECT 1 FROM app_state WHERE name='people_ann_active'").fetchone()
            if not candidate and not extent == observed == face_count:
                raise ValueError("distance rows do not cover the exact observations")
    except (PVIError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        raise PVIError("BACKUP_CORRUPT", "人物距离数据损坏或不完整", 409) from exc
