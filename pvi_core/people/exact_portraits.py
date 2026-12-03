"""Compute exact group portraits while limiting reads of the distance matrix."""

from array import array
from collections import OrderedDict
from contextlib import closing

from sqlalchemy import text

CACHE_GROUPS = 512
MAX_CACHED_GROUP_SIZE = 128


class ExactGroupPortraits:
    def __init__(self):
        self.revision = None
        self.recent = OrderedDict()

    def apply(self, tx, catalog, groups):
        # Revision stamps describe persisted matrix data. Group edits, visibility,
        # and ordering are captured by the exact ordered membership tuple.
        if self.revision != catalog.index_rev:
            self.revision = catalog.index_rev
            self.recent.clear()

        missing = []
        for group in groups:
            key = tuple(group["items"])
            cached = self.recent.get(key)
            if cached is None:
                missing.append((key, group))
            else:
                self.recent.move_to_end(key)
                group.update(rep=cached[0], distances=list(cached[1]))
        if not missing:
            return

        row = tx.connection.execute(text("SELECT rowid FROM people_index")).scalar_one()
        width = len(catalog.ids)
        if sum(len(key) for key, _ in missing if len(key) > 1) >= width // 2 and width > 0:
            # Dense work can be cheaper as one sequential BLOB read.
            matrix = array("f")
            matrix.frombytes(tx.connection.execute(text("SELECT distances FROM people_index")).scalar_one())
            for key, group in missing:
                self.decorate(key, group, lambda position: matrix, catalog.pos, stride=width)
            return

        raw = tx.connection.connection.driver_connection
        with closing(raw.blobopen("people_index", "distances", row, readonly=True)) as blob:
            def read_row(position):
                blob.seek(4 * position * width)
                values = array("f")
                values.frombytes(blob.read(4 * width))
                return values

            for key, group in missing:
                if len(key) == 1:
                    position = catalog.pos[key[0]]
                    blob.seek(4 * (position * width + position))
                    values = array("f")
                    values.frombytes(blob.read(4))
                    group.update(rep=key[0], distances=list(values))
                else:
                    self.decorate(key, group, read_row, catalog.pos)

    def decorate(self, key, group, read_row, positions, *, stride=0):
        columns = tuple(positions[face] for face in key)
        best = None
        for face, position in zip(key, columns, strict=True):
            row = read_row(position)
            start = position * stride
            values = tuple(row[start + column] for column in columns)
            candidate = sum(values), face
            if best is None or candidate < best:
                best, distances = candidate, values
        representative = best[1]
        group.update(rep=representative, distances=list(distances))
        if 1 < len(key) <= MAX_CACHED_GROUP_SIZE:
            self.recent[key] = (representative, distances)
            if len(self.recent) > CACHE_GROUPS:
                self.recent.popitem(last=False)
