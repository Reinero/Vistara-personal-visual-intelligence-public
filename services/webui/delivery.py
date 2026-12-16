"""Serve the single desktop UI; core API requests retain their own authentication."""
from pathlib import Path

DIST = Path(__file__).with_name("public")
REQUIRED = ("index.htm", "js/app.min.js", "js/vendor.min.js", "css/app.min.css", "css/vendor.min.css", "LICENSE.md")


def ready():
    return all((DIST / name).is_file() and (DIST / name).stat().st_size for name in REQUIRED)


class DesktopFrontend:
    def __init__(self, app, port, token, sessions, request_shutdown=None, read_thumbnail=None, gif_playback=None, read_detail=None, navigation=None):
        from services.webui.client import PVI, create_client

        self.backend = app
        self.client = create_client(
            PVI(f"http://127.0.0.1:{port}", token), DIST, port, sessions=sessions,
            request_shutdown=request_shutdown, read_thumbnail=read_thumbnail, gif_playback=gif_playback,
            read_detail=read_detail, navigation=navigation,
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope["path"]
            adapter = path.startswith(("/api/pvi/", "/api/post/")) or path in {"/api/posts", "/api/info"}
            if adapter or (not path.startswith("/api/") and path not in {"/api", "/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"}):
                return await self.client(scope, receive, send)
        return await self.backend(scope, receive, send)
