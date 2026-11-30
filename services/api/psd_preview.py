"""Ephemeral PSD preview commands for the shared local Core."""

from typing import Annotated
from uuid import UUID

from fastapi.responses import Response
from pydantic import Field

from pvi_core.assets.adapters.psd_layers import MAX_LAYERS
from pvi_core.assets.application.psd_preview import PsdPreview
from pvi_core.platform.config import StrictModel

LayerId = Annotated[int, Field(ge=0, lt=MAX_LAYERS)]


class Open(StrictModel):
    asset_id: UUID


class Render(StrictModel):
    visibility: dict[LayerId, bool] = Field(default_factory=dict, max_length=MAX_LAYERS)
    solo: LayerId | None = None
    opacity: dict[LayerId, Annotated[int, Field(ge=0, le=100)]] = Field(default_factory=dict, max_length=MAX_LAYERS)


def register_psd_preview(app, container):
    preview = PsdPreview(container)

    @app.post("/api/psd-preview/{session}/open")
    def open_preview(session: UUID, body: Open):
        return preview.open(str(session), str(body.asset_id))

    @app.post("/api/psd-preview/{session}/render")
    def render(session: UUID, body: Render):
        return Response(preview.render(str(session), body.visibility, body.solo, body.opacity), media_type="image/png")

    @app.post("/api/psd-preview/{session}/original")
    def original(session: UUID):
        return Response(preview.render(str(session), original=True), media_type="image/webp")

    @app.post("/api/psd-preview/{session}/touch")
    def touch(session: UUID):
        preview.touch(str(session))
        return {"open": True}

    @app.post("/api/psd-preview/{session}/close")
    def close(session: UUID):
        preview.close(str(session))
        return {"open": False}

    return preview
