from fastapi.testclient import TestClient

from services.api.app import create_app
from services.webui.delivery import ready


def test_desktop_bootstrap_and_routes(container):
    origin = f"http://127.0.0.1:{container.settings.api.port}"
    assert ready()
    with TestClient(create_app(container, "desktop-fixture"), base_url=origin) as web:
        assert "session-status" in web.get("/").text
        assert web.get("/api/info").status_code == 401
        assert web.get("/api/libraries").status_code == 401
        assert web.post("/ui-session", headers={"Origin":origin}).status_code == 403
        assert web.post("/ui-session", headers={"Origin": origin, "Authorization": "Bearer desktop-fixture"}).status_code == 403
        issued = web.post("/api/runtime/ui-ticket", headers={"Authorization": "Bearer desktop-fixture"},
                          json={"epoch": container.store.epoch()})
        assert issued.status_code == 201
        exchange = {"Origin": origin, "Authorization": "Bearer " + issued.json()["ticket"]}
        response = web.post("/ui-session", headers=exchange)
        assert web.post("/ui-session", headers=exchange).status_code == 403
        assert response.status_code == 204 and "HttpOnly" in response.headers["set-cookie"]
        for path in ("/", "/browse", "/imports", "/tag-browse-preview", "/tags/view=words"):
            assert "top-navigation-holder" in web.get(path).text
        ident = "12bc11e7-9a80-4136-81a1-2e9d1ba4ce36"
        assert web.get("/imports?library_id=" + ident).url.path == "/setting"
        assert web.get("/tags/view=words").url.path == "/"
        detail = web.get("/assets/" + ident)
        assert detail.url.path == "/post/" + ident and "content-holder" in detail.text
        assert web.get("/api/info").status_code == 200
        assert web.get("/api/libraries").status_code == 401
        assert web.get("/js/app.min.js").status_code == 200
        assert web.get("/albums").status_code == 410
        for missing in ("/js/missing.js", "/css/missing.css", "/assets/old.js", "/tags/missing.js"):
            assert web.get(missing).status_code == 404

def test_initial_home_exposes_retryable_projection_validation(monkeypatch, container):
    import json

    from services.webui.client import PVI

    def validating(self, path, *args, **kwargs):
        if path == "/api/libraries":
            return {"items": []}
        assert path == "/api/tags/source-set-state"
        return {"reason_code": "TAG_PROJECTION_VALIDATING"}

    monkeypatch.setattr(PVI, "read", validating)
    origin = f"http://127.0.0.1:{container.settings.api.port}"
    with TestClient(create_app(container, "desktop-fixture"), base_url=origin) as web:
        issued = web.post("/api/runtime/ui-ticket", headers={"Authorization": "Bearer desktop-fixture"},
                          json={"epoch": container.store.epoch()})
        assert issued.status_code == 201
        exchange = {"Origin": origin, "Authorization": "Bearer " + issued.json()["ticket"]}
        assert web.post("/ui-session", headers=exchange).status_code == 204
        rule = {"tab": "tags", "terms": json.dumps([{"field": "tag", "value": "rating:s"}])}
        response = web.get("/api/pvi/library-items", params={"state": json.dumps(rule)})
        assert response.status_code == 503
        assert response.json()["code"] == "TAG_PROJECTION_VALIDATING"

def test_people_match_accepts_a_bounded_same_origin_batch(container, monkeypatch):
    from uuid import UUID

    from services.webui.client import PVI

    selected = [str(UUID(int=i + 1)) for i in range(512)]

    def lookup(self, path, body=None):
        if path == "/api/libraries":
            return {"items": []}
        assert path == "/api/browse/gallery-scope"
        assert body["match_assets"] == selected
        assert body["tag_status"] == "has_tags"
        return {"assets": selected[:3]}

    monkeypatch.setattr(PVI, "read", lookup)
    origin = f"http://127.0.0.1:{container.settings.api.port}"
    with TestClient(create_app(container, "desktop-fixture"), base_url=origin) as web:
        issued = web.post("/api/runtime/ui-ticket", headers={"Authorization": "Bearer desktop-fixture"},
                          json={"epoch": container.store.epoch()})
        assert issued.status_code == 201
        exchange = {"Origin": origin, "Authorization": "Bearer " + issued.json()["ticket"]}
        assert web.post("/ui-session", headers=exchange).status_code == 204
        body = {"state": {"presence": "has_tags"}, "assets": selected}
        endpoint = "/api/pvi/people-match"
        assert web.post(endpoint, json=body).status_code == 403
        assert web.post(endpoint, headers={"Origin": origin}, json=body).json() == {"assets": selected[:3]}
        too_many = body | {"assets": [*selected, str(UUID(int=513))]}
        assert web.post(endpoint, headers={"Origin": origin}, json=too_many).status_code == 422

def test_shipped_digikam_settings_and_workstation_actions(container, monkeypatch):
    from services.webui.client import PVI
    from services.webui.delivery import DIST

    bundle = (DIST / "js/app.min.js").read_text(encoding="utf-8")
    calls = []
    monkeypatch.setattr(PVI, "read", lambda self, path, body=None, **kw: calls.append((path, body)) or {})
    origin = f"http://127.0.0.1:{container.settings.api.port}"
    with TestClient(create_app(container, "desktop-fixture"), base_url=origin) as web:
        ticket = web.post("/api/runtime/ui-ticket", headers={"Authorization": "Bearer desktop-fixture"},
                          json={"epoch": container.store.epoch()}).json()["ticket"]
        web.post("/ui-session", headers={"Origin": origin, "Authorization": "Bearer " + ticket}).raise_for_status()
        for action, target, payload in (
            ("digikam_settings", "/api/collections/digikam", None),
            ("digikam_detect", "/api/collections/digikam/detect", None),
            ("digikam_save", "/api/collections/digikam", {"enabled": False, "thumbnail_database": ""}),
        ):
            assert action in bundle
            web.post("/api/pvi/workstation", json={"action": action, "body": payload or {}},
                     headers={"Origin": origin, "Idempotency-Key": "735e875e-135f-4427-9754-aaf7e7f54bfb"}).raise_for_status()
            assert calls[-1] == (target, payload)
