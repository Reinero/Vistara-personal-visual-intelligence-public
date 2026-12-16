"""Store short postings as integer positions and dense postings as bit masks."""

from array import array


def _bit_mask(positions):
    result = bytearray(positions[-1] // 8 + 1)
    for position in positions:
        result[position // 8] |= 1 << (position % 8)
    return int.from_bytes(result, "little")


def posting_bits(value):
    return value if type(value) is int else _bit_mask(value)


class CompactMasks:
    def __init__(self):
        self.entries = {}

    def add(self, key, position):
        positions = self.entries.get(key)
        if positions is None:
            positions = self.entries[key] = array("I")
        if not positions or positions[-1] != position:
            positions.append(position)

    def compact(self):
        for key, positions in self.entries.items():
            if positions[-1] // 8 < len(positions) * positions.itemsize:
                self.entries[key] = _bit_mask(positions)

    def get(self, key, default=0):
        value = self.entries.get(key)
        if value is None:
            return default
        return posting_bits(value)

    def items(self):
        return ((key, self.get(key)) for key in self.entries)
