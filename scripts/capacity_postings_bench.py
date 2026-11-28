"""Measure dense and sparse in-process postings for a full synthetic vocabulary."""

import argparse
import json
import random
import sys
from pathlib import Path
from time import perf_counter, perf_counter_ns

from pvi_core.taxonomy.compact_masks import CompactMasks
from scripts.capacity_person_bench import peak_rss


def measure(assets, vocabulary, rounds):
    when = perf_counter()
    masks = CompactMasks()
    for position in range(assets):
        masks.add(position % vocabulary, position)
        if position % 3 == 0:
            masks.add("frequent", position)
    masks.compact()
    constructed = perf_counter() - when
    visible_bits = bytearray((assets + 7) // 8)
    for position in range(assets):
        if position % 5:
            visible_bits[position // 8] |= 1 << (position % 8)
    visible = int.from_bytes(visible_bits, "little")
    rng = random.Random(20261126)
    samples = []
    for i in range(rounds):
        key = "frequent" if i % 5 == 0 else rng.randrange(vocabulary)
        expected = range(0, assets, 3) if key == "frequent" else range(key, assets, vocabulary)
        started = perf_counter_ns()
        count = (masks.get(key) & visible).bit_count()
        duration = (perf_counter_ns() - started) / 1e6
        assert count == sum(position % 5 != 0 for position in expected)
        samples.append({"key": key, "visible_count": count, "ms": duration})
    intact = sys.getsizeof(masks.entries) + sum(
        sys.getsizeof(key) + sys.getsizeof(value) for key, value in masks.entries.items()
    )
    # CPython's storage size for a bit mask ends at the highest posting.
    digits = sys.int_info.bits_per_digit
    digit_bytes = sys.int_info.sizeof_digit
    baseline = sys.getsizeof(0) - digit_bytes
    dense_estimate = sys.getsizeof(masks.entries) + sum(
        sys.getsizeof(key)
        + baseline
        + (1 + (values[-1] if type(values) is not int else values.bit_length() - 1) // digits) * digit_bytes
        for key, values in masks.entries.items()
    )
    return dict(
        assets=assets,
        labels=vocabulary + 1,
        retained_bytes=intact,
        all_int_estimate_bytes=dense_estimate,
        build_s=constructed,
        peak_rss_bytes=peak_rss(),
        samples=samples,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--assets", type=int, default=1_000_000)
    parser.add_argument("--vocabulary", type=int, default=41_737)
    parser.add_argument("--rounds", type=int, default=200)
    args = parser.parse_args()
    if args.assets < args.vocabulary or min(args.vocabulary, args.rounds) < 1:
        parser.error("Use positive sizes with at least one observation per label")
    with args.output.open("x", encoding="utf8") as stream:
        json.dump(measure(args.assets, args.vocabulary, args.rounds), stream, indent=2)
        stream.write("\n")
