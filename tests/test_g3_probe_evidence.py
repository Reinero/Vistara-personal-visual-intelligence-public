import json
import sqlite3
from contextlib import closing

import pytest

from scripts.probe_pixai_g3 import verify_publication
from scripts.probe_pixai_g3_interrupt import events


def test_publication_rejects_current_projection_with_a_competing_prediction(tmp_path):
    path = tmp_path / "data/db/pvi.sqlite3"
    path.parent.mkdir(parents=True)
    output = {"asset_id": "asset", "prediction_id": "other-recipe", "checksum": "other-sha"}
    frozen = {"source_set_id": "source-set", "sources": [{"outputs": [output]}]}
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE tag_source_builds(job_id TEXT, input_json TEXT)")
        db.execute("INSERT INTO tag_source_builds VALUES (?,?)", ("job", json.dumps(frozen)))
    ready = {"current": True, "active_source_set_id": "source-set", "projection_id": "projection"}
    with pytest.raises(RuntimeError, match="different set or prediction reference"):
        verify_publication(tmp_path, "job", [("asset", "expected", "sha", "cpu")], ready)
    assert (
        verify_publication(tmp_path, "job", [("asset", "other-recipe", "other-sha", "cpu")], ready)[
            "verified_reference_count"
        ]
        == 1
    )
    frozen["sources"][0]["outputs"].append(output)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE tag_source_builds SET input_json = ?", (json.dumps(frozen),))
    with pytest.raises(RuntimeError, match="different set or prediction reference"):
        verify_publication(tmp_path, "job", [("asset", "other-recipe", "other-sha", "cpu")], ready)


def test_interrupted_observer_partial_line_cannot_be_a_completed_window(tmp_path):
    cursor = tmp_path / "native.jsonl"
    cursor.write_bytes(b'{"event":"gpu_pending","op_id":1}\n{"event":"gpu_complete"')
    assert events(cursor) == [{"event": "gpu_pending", "op_id": 1}]
