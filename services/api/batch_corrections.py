from typing import Literal

from fastapi import Query, Request
from pydantic import Field

from pvi_core.kernel.tag_types import checksum, require
from pvi_core.platform.config import StrictModel
from pvi_core.workflows.batch_corrections import PATH, BatchCorrections


class Command(StrictModel):
    scope: Literal["GLOBAL", "SOURCE"]
    model_source_id: str | None = None
    target_key: dict[str, str]
    action: Literal["ADD_CONFIRMED", "SUPPRESS_PREDICTION"]
    context_kind: Literal["DRAFT", "PUBLISHED"] | None = None
    expected_profile_id: str | None = None
    expected_source_set_id: str | None = None
    reason: str = Field(default="", max_length=2000)


class Preview(StrictModel):
    selection_id: str = Field(min_length=1, max_length=128)
    snapshot_checksum: str = Field(pattern="^[a-f0-9]{64}$")
    expected_selection_revision: int = Field(ge=1, strict=True)
    command: Command


class Target(StrictModel):
    asset_id: str = Field(min_length=1, max_length=128)
    expected_target_revision: int = Field(ge=0, strict=True)


class Apply(Preview):
    items: list[Target] = Field(min_length=1, max_length=200)
    preview_checksum: str = Field(pattern="^[a-f0-9]{64}$")


class Undo(StrictModel):
    operation_key: str = Field(min_length=1, max_length=128)
    expected_result_checksum: str = Field(pattern="^[a-f0-9]{64}$")


def register_batch_corrections(app, c, mutate):
    workflow = BatchCorrections(c)

    @app.get(PATH + "/targets")
    def targets(
        source_id: str,
        q: str = Query("", max_length=128),
        cursor: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ):
        import unicodedata

        c.tags.available()
        with c.store.read() as tx:
            pointer = c.tags.sources.pointer(tx)
            member = next((m for m in pointer["members"] if m["source_id"] == source_id), None)
            require(
                member is not None and c.tags.sources.get(tx, source_id)["state"] == "AVAILABLE",
                "SOURCE_CONTEXT_CHANGED",
            )
            profile = c.tags.profile(tx, member["profile_id"])
            vocabulary = c.tags.vocabulary(tx, profile["vocabulary_version"])
            model = c.taggers.manifest(tx, profile["fingerprint"])
            signature = checksum(
                [
                    source_id,
                    member,
                    pointer["source_set_id"],
                    pointer["activation_revision"],
                    c.store.revision(tx, "source_registry"),
                    q,
                ]
            )
            rows = []
            for label in model["label_data"]:
                if q.casefold() not in (label["name"] + " " + label["category"]).casefold():
                    continue
                rows.append(
                    {
                        "label_id": label["label_id"],
                        "label": label["name"],
                        "category": label["category"],
                        "target_key": {
                            "namespace": unicodedata.normalize("NFC", vocabulary["namespace"]),
                            "raw_category": unicodedata.normalize("NFC", label["category"]),
                            "raw_tag": unicodedata.normalize("NFC", label["name"]),
                        },
                    }
                )
            offset = 0
            if cursor:
                parts = cursor.split(":")
                require(len(parts) == 2 and parts[0] == signature and parts[1].isdigit(), "CURSOR_STALE")
                offset = int(parts[1])
                require(offset <= len(rows), "CURSOR_STALE")
            return {
                "items": rows[offset : offset + limit],
                "next_cursor": f"{signature}:{offset + limit}" if offset + limit < len(rows) else None,
                "source_id": source_id,
                "profile_id": member["profile_id"],
                "source_set_id": pointer["source_set_id"],
                "activation_revision": pointer["activation_revision"],
            }

    @app.post(PATH + "/preview")
    def preview(body: Preview):
        with c.store.read() as tx:
            return workflow.preview(tx, body.model_dump())

    @app.post(PATH)
    def apply(body: Apply, request: Request):
        return mutate(
            request,
            lambda tx: (
                200,
                workflow.apply(tx, body.model_dump(), request.headers.get("idempotency-key", "")),
            ),
        )

    @app.post(PATH + "/undo")
    def undo(body: Undo, request: Request):
        return mutate(
            request,
            lambda tx: (
                200,
                workflow.undo(tx, body.model_dump(), request.headers.get("idempotency-key", "")),
            ),
        )
