"""Compare complete formal CLI pages with deterministic fixture truth."""

import argparse
import hashlib
import json
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from typer.testing import CliRunner

from scripts.home_tag_capacity import asset_id
from services.cli.main import app


def check(folder):
    fixture = json.loads((folder / "fixture.json").read_text(encoding="utf8"))
    count = fixture["visible"]
    results = {}
    runner = CliRunner()
    wd, pix = [m["source_id"] for m in fixture["members"]]
    request = folder / "cli-request.json"
    for source in ("any", "wd", "pixai", "all"):
        ids = {"any": [], "all": [], "wd": [wd], "pixai": [pix]}[source]
        for tag in ("test_shape", "blue_sky", "NOT raw_tag:test_shape"):
            query = tag if tag.startswith("NOT ") else "raw_tag:" + tag
            body = dict(
                query_schema_version=3,
                filter_query=query,
                limit=200,
                label_scope="PREDICTED" if source == "all" else "EFFECTIVE",
                prediction_scope=dict(
                    selection="FIXED_SOURCES" if ids else "ALL_ACTIVE",
                    source_ids=ids,
                    support="ALL" if source == "all" else "ANY",
                ),
            )
            observed = []
            while True:
                request.write_text(json.dumps({"body": body}), encoding="utf8")
                response = runner.invoke(
                    app,
                    [
                        "agent",
                        "call",
                        "search",
                        "--config",
                        str(folder / "local.toml"),
                        "--input",
                        str(request),
                    ],
                )
                assert response.exit_code == 0, response.stdout
                page = json.loads(response.stdout)["result"]
                assert page["projection_version"] == fixture["projection"]
                observed.extend(a["asset_id"] for a in page["items"])
                cursor = page["next_cursor"]
                if not cursor:
                    break
                body["cursor"] = cursor

            def expected(i):
                if tag == "blue_sky":
                    return i == 10001
                positive = i % 10 == 1 or i == count
                if tag.startswith("NOT "):
                    return source in {"wd", "all"} and i % 10 == 0 and not positive
                return positive and (source not in {"pixai", "all"} or i % 2)

            truth = {asset_id(i) for i in range(1, count + 1) if expected(i)}
            assert len(observed) == len(set(observed)) and set(observed) == truth, (
                source,
                tag,
                len(observed),
                len(truth),
            )
            results[source + "/" + tag] = dict(
                count=len(observed), ordered_sha256=hashlib.sha256("\n".join(observed).encode()).hexdigest()
            )
    if count == 10001:
        results["saved_candidate"] = alias_and_cursor(folder, fixture)
    return results


def alias_and_cursor(folder, fixture):
    session = json.loads((folder / "data/runtime/session.json").read_text(encoding="utf8"))

    def request(path, body=None):
        req = Request(
            session["url"] + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": "Bearer " + session["token"],
                "Content-Type": "application/json",
                "Idempotency-Key": uuid.uuid4().hex,
            },
        )
        with urlopen(req, timeout=60) as res:
            return json.load(res)

    prefix = "/api/browse/tag-index?"
    args = dict(projection_id=fixture["projection"], source="any", limit=1)
    first = request(prefix + urlencode(args))
    cursor = first["next_cursor"]
    assert cursor
    models = request("/api/tags/predictors?limit=2")["items"]
    wd = next(m["fingerprint"] for m in models if "SmilingWolf" in m["tagger_id"])
    names = f"/api/tags/predictors/{wd}/candidate-names/0"
    old = request(names)
    changed = request(names, dict(expected_revision=old["revision"], names=["容量复核新词"]))
    try:
        assert (
            request(
                prefix + urlencode(args | {"source": fixture["members"][0]["source_id"], "q": "容量复核新词"})
            )["items"][0]["count"]
            == 1
        )
        try:
            request(prefix + urlencode(args | {"cursor": cursor}))
        except HTTPError as e:
            assert e.code == 409 and json.load(e)["error"]["code"] == "CURSOR_STALE"
        else:
            raise AssertionError("old cursor accepted")
    finally:
        request(names, dict(expected_revision=changed["revision"], names=old["names"]))
    return {"matched": 1, "old_cursor_refused": True, "projection": fixture["projection"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    (args.folder / "cli-truth.json").write_text(json.dumps(check(args.folder), indent=2), encoding="utf8")
