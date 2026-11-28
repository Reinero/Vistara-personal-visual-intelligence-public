"""Isolated tag-postings microbenchmark, with no production DB access.

python -m scripts.capacity_tag_bench NEW_DIR --assets 10000 --rounds 100
Add --baseline-json FILE --covered-assets 448 for a frozen PVI baseline.json
with raw -> tag -> WD/PixAI -> rows keyed by asset ID. Actual joint tag
patterns are resampled with replacement, then source coverage is thinned.
Run --engine sqlite/int/roaring separately for external process telemetry.
"""

import argparse
import hashlib
import json
import math
import platform
import random
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

SOURCES = ("WD", "PixAI")


def profiles_from_file(path, covered):
    raw = path.read_bytes()
    by_asset = defaultdict(lambda: [set(), set()])
    data = json.loads(raw)["raw"]
    if len(data) < 2:
        raise ValueError("need at least two real tag result sets")
    # Keep the asset digest as a join key only; filenames never enter reports.
    projections = set()
    for tag, scopes in data.items():
        for sid, source in enumerate(SOURCES):
            rows = scopes[source]["rows"]
            if not isinstance(rows, dict):
                raise ValueError("expected rows keyed by asset ID")
            projections.add(scopes[source]["projection"])
            for aid in rows:
                by_asset[aid][sid].add(tag)
    if len(projections) != 1 or len(by_asset) > covered or not covered:
        raise ValueError("inconsistent projection or covered-asset denominator")
    profiles = [by_asset[aid] for aid in sorted(by_asset)]
    profiles.extend(([set(), set()] for _ in range(covered - len(profiles))))
    return profiles, hashlib.sha256(raw).hexdigest()


def builtins():
    # Deterministic fallback with correlated terms and a rare second source hit.
    rows = []
    for i in range(256):
        wd = {"outside"} if i % 4 else set()
        px = {"outside"} if i % 5 else set()
        if i % 3 == 0:
            wd.add("sky")
        if i % 4 == 2:
            px.add("sky")
        if i % 11 == 0:
            wd.add("blue")
        if i in {8, 55}:
            px.update(("sky", "blue"))
        rows.append((wd, px))
    return rows


def stream(profiles, n, seed):
    rng = random.Random(seed)
    for aid in range(n):
        sample = rng.choice(profiles)
        # Common unknowns and partial coverage on purpose. A covered row may
        # have an empty tag set, distinguishable from a missing source.
        original_missing = rng.randrange(10) == 0
        yield aid, tuple(None if original_missing or rng.randrange(8) == 0 else tags for tags in sample)


def workload(profiles):
    counts = Counter(tag for row in profiles for tags in row for tag in tags)
    if len(counts) < 2:
        raise ValueError("need two nonempty tag result sets")
    tags = sorted(counts, key=lambda key: (-counts[key], key))
    a, b = tags[0], tags[-1]
    return {
        "hot_WD": ("atom", 0, a),
        "rare_ANY": ("or", ("atom", 0, b), ("atom", 1, b)),
        "hot_ALL": ("and", ("atom", 0, a), ("atom", 1, a)),
        "and_not": ("and", ("atom", 0, a), ("not", ("atom", 1, b))),
        "not_compound": ("not", ("or", ("atom", 0, a), ("atom", 1, b))),
    }


def scalar(expr, data):
    code, *args = expr
    if code == "atom":
        sid, tag = args
        return 0 if data[sid] is None else 1 if tag in data[sid] else -1
    if code == "not":
        return -scalar(args[0], data)
    left, right = (scalar(part, data) for part in args)
    return min(left, right) if code == "and" else max(left, right)


def oracle(rows, n, queries):
    words = {key: [bytearray((n + 7) // 8), bytearray((n + 7) // 8)] for key in queries}
    for aid, row in rows:
        for key, expr in queries.items():
            result = scalar(expr, row)
            if result:
                words[key][int(result < 0)][aid // 8] |= 1 << (aid % 8)
    return {k: tuple(bytes(w) for w in pair) for k, pair in words.items()}


def bitmap_pair(expr, get):
    code, *parts = expr
    if code == "atom":
        sid, tag = parts
        positive = get((sid, tag))
        return positive, get((sid, None)) ^ positive
    t, f = bitmap_pair(parts[0], get)
    if code == "not":
        return f, t
    u, v = bitmap_pair(parts[1], get)
    return (t & u, f | v) if code == "and" else (t | u, f & v)


def ord_bytes(ids, n):
    bits = bytearray((n + 7) // 8)
    for aid in ids:
        bits[aid // 8] |= 1 << (aid % 8)
    return bytes(bits)


class BitIndex:
    def __init__(self, engine, rows, n):
        self.engine = engine
        self.n = n
        if engine == "roaring":
            from pyroaring import BitMap

            self.index = defaultdict(BitMap)
        else:
            self.index = defaultdict(bytearray)
        for aid, row in rows:
            for sid, tags in enumerate(row):
                if tags is None:
                    continue
                for key in (None, *tags):
                    dest = self.index[sid, key]
                    if engine == "roaring":
                        dest.add(aid)
                    else:
                        offset = aid // 8
                        if len(dest) <= offset:
                            dest.extend(bytes(offset + 1 - len(dest)))
                        dest[offset] |= 1 << (aid % 8)
        if engine == "int":
            self.index = defaultdict(int, ((k, int.from_bytes(v, "little")) for k, v in self.index.items()))

    def evaluate(self, expr, full=False):
        true, false = bitmap_pair(expr, self.index.__getitem__)
        if self.engine == "int":
            if full:
                return tuple(v.to_bytes((self.n + 7) // 8, "little") for v in (true, false))
            return true.bit_count(), false.bit_count()
        if full:
            return tuple(ord_bytes(v, self.n) for v in (true, false))
        return len(true), len(false)


class SQLIndex:
    def __init__(self, directory, rows, n):
        self.n = n
        self.db = sqlite3.connect(directory / "postings.sqlite3")
        self.db.executescript("""
        CREATE TABLE ready(s INTEGER, a INTEGER, PRIMARY KEY(s,a)) WITHOUT ROWID;
        CREATE TABLE term(s INTEGER, t INTEGER, a INTEGER, PRIMARY KEY(s,t,a)) WITHOUT ROWID;
        """)
        self.tags = {}
        ready, terms = [], []
        for aid, row in rows:
            for sid, tags in enumerate(row):
                if tags is None:
                    continue
                ready.append((sid, aid))
                for tag in sorted(tags):
                    terms.append((sid, self.tags.setdefault(tag, len(self.tags)), aid))
            if (aid + 1) % 512 == 0:
                self.flush(ready, terms)
        self.flush(ready, terms)
        self.db.execute("CREATE INDEX asset_terms ON term(a,s,t)")
        self.db.execute("ANALYZE")
        self.db.commit()
        self.compiled = {}

    def flush(self, ready, terms):
        self.db.executemany("INSERT INTO ready VALUES(?,?)", ready)
        self.db.executemany("INSERT INTO term VALUES(?,?,?)", terms)
        self.db.commit()
        ready.clear()
        terms.clear()

    def compile(self, expr, positive):
        code, *parts = expr
        if code == "atom":
            sid, tag = parts
            t = self.tags.get(tag, -1)
            sql = f"SELECT a FROM term WHERE s={sid} AND t={t}"
            if not positive:
                sql = f"SELECT a FROM ready WHERE s={sid} EXCEPT " + sql
            return sql
        if code == "not":
            return self.compile(parts[0], not positive)
        op = "INTERSECT" if (code == "and") == positive else "UNION"
        a, b = (self.compile(part, positive) for part in parts)
        return f"SELECT a FROM ({a}) {op} SELECT a FROM ({b})"

    def evaluate(self, expr, full=False):
        if expr not in self.compiled:
            self.compiled[expr] = [self.compile(expr, sign) for sign in (True, False)]
        if full:
            return tuple(
                ord_bytes((r[0] for r in self.db.execute(sql)), self.n) for sql in self.compiled[expr]
            )
        return tuple(
            self.db.execute(f"SELECT count(*) FROM ({sql})").fetchone()[0] for sql in self.compiled[expr]
        )


def run(args):
    directory = args.output
    directory.mkdir(parents=True, exist_ok=False)
    profiles, source = (
        profiles_from_file(args.baseline_json, args.covered_assets)
        if args.baseline_json
        else (builtins(), "builtin_correlated_profiles_v1")
    )
    queries = workload(profiles)
    result = dict(
        kind="tag_postings_microbenchmark",
        os=platform.platform(),
        python=sys.version,
        sqlite=sqlite3.sqlite_version,
        assets=args.assets,
        rounds=args.rounds,
        seed=args.seed,
        source=source,
        source_rows=len(profiles),
        queries=queries,
        engines={},
        scope="resampled raw source hits; synthetic coverage; closed vocabulary; counts only timed",
    )
    expected = oracle(stream(profiles, args.assets, args.seed), args.assets, queries)
    for engine in args.engine or ("sqlite", "int", "roaring"):
        start = time.perf_counter()
        rows = stream(profiles, args.assets, args.seed)
        if engine == "sqlite":
            index = SQLIndex(directory, rows, args.assets)
        elif engine == "roaring":
            try:
                import pyroaring
            except ModuleNotFoundError as e:
                if e.name != "pyroaring":
                    raise
                result["engines"][engine] = {
                    "status": "UNMEASURED",
                    "reason": "optional dependency unavailable",
                }
                continue
            result["pyroaring"] = getattr(pyroaring, "__version__", "unknown")
            index = BitIndex(engine, rows, args.assets)
        else:
            index = BitIndex(engine, rows, args.assets)
        item = dict(status="PASS", build_s=time.perf_counter() - start, queries={})
        result["engines"][engine] = item
        try:
            for key, expr in queries.items():
                observed = index.evaluate(expr, full=True)
                if observed != expected[key]:
                    raise ValueError(f"three-valued result set mismatch: {engine} {key}")
                counts = tuple(sum(byte.bit_count() for byte in bits) for bits in observed)
                timings = []
                for _ in range(args.rounds):
                    started = time.perf_counter()
                    measured = index.evaluate(expr)
                    timings.append((time.perf_counter() - started) * 1000)
                    if counts != measured:
                        raise ValueError(f"result count mismatch: {engine} {key}")
                ordered = sorted(timings)
                item["queries"][key] = dict(
                    hits=counts[0],
                    unknown=args.assets - sum(counts),
                    raw_ms=timings,
                    percentiles_ms={
                        f"p{p}": ordered[math.ceil(len(ordered) * p / 100) - 1] for p in (50, 95, 99)
                    },
                    result_digest=hashlib.sha256(b"".join(observed)).hexdigest(),
                )
        finally:
            if engine == "sqlite":
                index.db.close()
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="fresh output directory")
    parser.add_argument("--assets", type=int, default=10000)
    parser.add_argument("--rounds", type=int, default=100)
    parser.add_argument("--seed", type=int, default=20261126)
    parser.add_argument("--baseline-json", type=Path, help="pilot baseline.json with raw source result sets")
    parser.add_argument(
        "--covered-assets", type=int, default=448, help="fully covered original source population"
    )
    parser.add_argument("--engine", action="append", choices=("sqlite", "int", "roaring"))
    args = parser.parse_args()
    if not 1 <= args.assets < 2**32 or args.rounds < 1 or args.covered_assets < 1:
        parser.error("require positive assets (<2^32), rounds and covered-assets")
    output = run(args)
    (args.output / "result.json").write_text(json.dumps(output, indent=2) + "\n", encoding="utf8")
    print(
        json.dumps({"assets": args.assets, "engines": {k: v["status"] for k, v in output["engines"].items()}})
    )
