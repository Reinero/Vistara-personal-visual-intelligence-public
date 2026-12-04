"""Require an executed, successful JUnit testcase for each public CI contract."""
import argparse
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("suite", choices=("python", "node"))
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    manifest = Path(__file__).with_name(f"required-{args.suite}.txt")
    required = manifest.read_text().splitlines()
    if not required or len(set(required)) != len(required):
        raise SystemExit("Empty or duplicate required test inventory")
    passed = Counter()
    for case in ElementTree.parse(args.report).iter("testcase"):
        name = case.attrib["name"]
        if args.suite == "python":
            module = case.attrib["classname"].replace(".", "/")
            name = f"{module}.py::{name}"
        if any(case.find(tag) is not None for tag in ("failure", "error", "skipped")):
            raise SystemExit(f"Required test did not pass: {name}")
        passed[name] += 1
    if passed != Counter(required):
        raise SystemExit(f"Test inventory differs: missing {Counter(required) - passed}, extra {passed - Counter(required)}")
    print(f"Verified {len(passed)} executed {args.suite} tests")


if __name__ == "__main__":
    main()
