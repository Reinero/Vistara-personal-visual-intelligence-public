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
