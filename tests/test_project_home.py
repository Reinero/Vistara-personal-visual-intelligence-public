from pathlib import Path

from sqlalchemy import text

from services.desktop.project import open_project
from services.desktop.runtime_controller import RuntimeController


def test_direct_first_open_and_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("PVI_CONFIG", raising=False)
    opened = []

    def start(self, config):
        opened.append(Path(config))
        return {"url": "http://127.0.0.1:8765/session#ticket=fixture", "status": {}}

    monkeypatch.setattr(RuntimeController, "start", start)
    monkeypatch.setattr(RuntimeController, "probe", lambda *a: None)
    urls = []
    for _ in range(2):
        open_project(browser=lambda url: urls.append(url) or True)
    assert urls == ["http://127.0.0.1:8765/session#ticket=fixture"] * 2
    assert opened[0] == opened[1] and opened[0].is_file()


def test_add_collection_queues_only_catalog(container, client, source):
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE tag_prediction_settings SET auto_process_new=1"))
    payload = {"display_name": "相册", "root": str(source)}

    def add():
        r = client.post(
            "/api/collections/local", json=payload, headers={"Idempotency-Key": "same-collection"}
        )
        assert r.status_code == 202, r.text
        return r.json()

    assert add() == add()
    with container.store.read() as tx:
        jobs = tx.connection.execute(text("SELECT kind,payload_json FROM jobs")).all()
        assert len(jobs) == 1 and jobs[0].kind == "workflows.library_ingest"
        import json

        assert json.loads(jobs[0].payload_json)["plan_visual"] is False
        assert not tx.connection.execute(
            text("SELECT auto_process_new FROM tag_prediction_settings")
        ).scalar()


def test_remove_collection_keeps_original_and_revives_registration(container,client,source):
    import hashlib

    from services.worker.main import run_worker

    raw=source/"blue.png"
    before=hashlib.sha256(raw.read_bytes()).digest()
    body={"display_name":"样本","root":str(source)}
    def post(path,data,key):
        return client.post(path,json=data,headers={"Idempotency-Key":key})
    first=post("/api/collections/local",body,"add").json()
    run_worker(container,once=True)
    job=client.get("/api/jobs/"+first["job_id"]).json()
    assert job["checkpoint"]["processed"]==job["checkpoint"]["total"]==1
    remove="/api/libraries/"+first["library_id"]+"/disable"
    assert post(remove,{"expected_revision":first["revision"]+1},"stale").status_code==409
    assert post(remove,{"expected_revision":first["revision"]},"remove").status_code==200
    assert not client.get("/api/assets").json()["items"]
    again=post("/api/collections/local",body,"readd").json()
    assert again["library_id"]==first["library_id"]
    run_worker(container,once=True)
    assert len(client.get("/api/assets").json()["items"])==1
    assert hashlib.sha256(raw.read_bytes()).digest()==before

def test_recover_last_config_only_after_successful_open(tmp_path, monkeypatch):
    import json
    from tkinter import filedialog

    import pytest

    from pvi_core.kernel.types import PVIError
    from pvi_core.platform.config import Settings
    from services.desktop.runtime_controller import initialize, write_profile

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("PVI_CONFIG", raising=False)
    settings = Settings(data_dir=tmp_path / "selected")
    initialize(settings)
    config = write_profile(settings, tmp_path / "original.toml")
    pointer = tmp_path / "PVI-launcher/last-profile.json"
    pointer.parent.mkdir()
    monkeypatch.setattr(RuntimeController, "probe", lambda *_: None)
    monkeypatch.setattr(RuntimeController, "start", lambda *_: {
        "url": f"http://127.0.0.1:{settings.api.port}/session#ticket=fixture", "status": {},
    })
    for invalid in ("{", json.dumps({"config": str(tmp_path / "moved.toml")})):
        pointer.write_text(invalid)
        monkeypatch.setattr(filedialog, "askopenfilename", lambda **_: "")
        with pytest.raises(PVIError) as cancelled:
            open_project(browser=lambda _: pytest.fail("Cancelled selection opened a browser"))
        assert cancelled.value.code == "ENTRY_CANCELLED"
        assert pointer.read_text() == invalid
        monkeypatch.setattr(filedialog, "askopenfilename", lambda **_: str(config))
        opened = open_project(browser=lambda _: True)
        assert opened["entry"].data_dir == settings.data_dir
        assert Path(json.loads(pointer.read_text())["config"]).is_file()
        assert not (tmp_path / "PVI/db/pvi.sqlite3").exists()
