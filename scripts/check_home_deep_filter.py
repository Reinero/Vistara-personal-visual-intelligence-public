"""Read the isolated deep-page fixture through formal CLI and Home APIs."""
import argparse
import json
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPCookieProcessor

from typer.testing import CliRunner

from services.cli.main import app


def check(root):
    fixture = json.loads((root / "fixture.json").read_text(encoding="utf-8"))
    session = json.loads((root / "data/runtime/session.json").read_text(encoding="utf-8"))
    query = 'raw_tag:"test_shape" AND NOT raw_tag:"blue_sky"'
    rule = dict(
        filter_query=query, query_schema_version=3, label_scope="EFFECTIVE", limit=200,
        prediction_scope=dict(selection="FIXED_SOURCES", source_ids=[fixture["members"][0]["source_id"]], support="ANY"),
    )
    body_path = root / "cli-deep-filter-request.json"
    runner = CliRunner()
    ids = []
    while True:
        body_path.write_text(json.dumps({"body": rule}), encoding="utf-8")
        res = runner.invoke(app, ["agent", "call", "search", "--config", str(root/"local.toml"), "--input", str(body_path)])
        assert res.exit_code == 0, res.stdout
        page = json.loads(res.stdout)["result"]
        assert page["projection_version"] == fixture["projection"]
        ids.extend(a["asset_id"] for a in page["items"])
        if not page["next_cursor"]:
            break
        rule["cursor"] = page["next_cursor"]
    opener = build_opener(HTTPCookieProcessor())
    url = session["url"]
    with opener.open(Request(url+"/ui-session", method="POST", headers={"Origin":url,"Authorization":"Bearer "+session["token"]})):
        pass
    terms = [{"field":"raw_tag","value":"test_shape","group":"include"},{"field":"raw_tag","value":"blue_sky","group":"exclude"}]
    home = []
    for offset in range(0, len(ids), 42):
        state = dict(tab="tags", source="wd", terms=json.dumps(terms), offset=offset)
        with opener.open(url+"/api/pvi/library-items?"+urlencode({"state":json.dumps(state)}),timeout=30) as res:
            page = json.load(res)
        assert page["offset"] == offset and page["total_count"] == len(ids)
        home.extend(a["id"] for a in page["items"])
    assert home == ids and len(set(ids)) == len(ids) == 1000
    (root/"deep-cli-filter.json").write_text(json.dumps({"count":len(ids),"projection":fixture["projection"]}),encoding="utf-8")
    print("WD AND NOT:",len(ids),"ordered assets agree")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    check(parser.parse_args().root.resolve())
