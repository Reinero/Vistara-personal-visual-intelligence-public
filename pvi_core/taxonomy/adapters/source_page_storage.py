"""Store and resolve immutable frozen publication pages by their original digest."""

import hashlib
import json

from sqlalchemy import text

from pvi_core.kernel.source_publication_input import MARKER, decode_page
from pvi_core.kernel.tag_types import checked, require

INLINE_PAGE_SQL = "SELECT ordinal,data_json FROM tag_source_input_pages WHERE build_id=:id ORDER BY ordinal"
SHARED_PAGE_SQL = """
    SELECT p.ordinal,CASE WHEN p.blob_digest IS NULL THEN p.data_json
        WHEN p.data_json='' THEN b.data END,p.blob_digest
    FROM tag_source_input_pages p
    LEFT JOIN tag_source_input_blobs b ON b.digest=p.blob_digest
    WHERE p.build_id=:id ORDER BY p.ordinal
"""
SHARED_PAGE_CODEC = "source-input-page-pool-v1"
SHARED_PAGE_REVISION = "0036_source_input_page_pool"
POOL_TRIGGERS = {
    "tag_source_input_blob_immutable": """
        CREATE TRIGGER tag_source_input_blob_immutable BEFORE UPDATE ON tag_source_input_blobs
        BEGIN SELECT RAISE(ABORT, 'Frozen source page blobs are immutable'); END
    """,
    "tag_source_input_blob_delete": """
        CREATE TRIGGER tag_source_input_blob_delete AFTER DELETE ON tag_source_input_pages
        WHEN OLD.blob_digest IS NOT NULL BEGIN
            DELETE FROM tag_source_input_blobs WHERE digest=OLD.blob_digest
            AND NOT EXISTS(SELECT 1 FROM tag_source_input_pages WHERE blob_digest=OLD.blob_digest);
        END
    """,
    "tag_source_input_blob_repoint": """
        CREATE TRIGGER tag_source_input_blob_repoint AFTER UPDATE OF blob_digest ON tag_source_input_pages
        WHEN OLD.blob_digest IS NOT NULL AND OLD.blob_digest IS NOT NEW.blob_digest BEGIN
            DELETE FROM tag_source_input_blobs WHERE digest=OLD.blob_digest
            AND NOT EXISTS(SELECT 1 FROM tag_source_input_pages WHERE blob_digest=OLD.blob_digest);
        END
    """,
}


def _digests(header):
    return [digest for section in header.get(MARKER, ()) for digest in section["digests"]]


def _verified_text(page, digest):
    raw = decode_page(page)
    require(hashlib.sha256(raw.encode("utf8")).hexdigest() == digest, "TAG_ARTIFACT_INVALID")
    return raw


def store_input_pages(tx, build_id, header, pages):
    if not pages:
        return
    db = tx.connection
    digests = _digests(header)
    require(len(pages) == len(digests), "TAG_ARTIFACT_INVALID")
    encoded = dict(zip(digests, pages, strict=True))
    exists = set(db.execute(text("""
        SELECT digest FROM tag_source_input_blobs WHERE digest IN (SELECT value FROM json_each(:digests))
    """), {"digests": json.dumps(list(encoded))}).scalars())
    previous = db.execute(text("""
        SELECT b.build_id,b.input_json,b.checksum
        FROM tag_source_builds b
        JOIN tag_source_active a ON a.projection_id=b.projection_id
        WHERE b.state='SUCCEEDED' AND b.input_artifact IS NULL
        ORDER BY b.build_id LIMIT 1
    """)).mappings().first()
    if previous:
        prior_digests = _digests(checked(previous["input_json"], previous["checksum"]))
        ordinal = {index: digest for index, digest in enumerate(prior_digests) if digest in encoded}
        old_pages = db.execute(text("""
            SELECT ordinal,data_json FROM tag_source_input_pages
            WHERE build_id=:id AND blob_digest IS NULL ORDER BY ordinal
        """), {"id": previous["build_id"]})
        for index, value in old_pages.fetchall():
            if index not in ordinal:
                continue
            digest = ordinal[index]
            require(_verified_text(value, digest) == _verified_text(encoded[digest], digest), "TAG_ARTIFACT_INVALID")
            if digest not in exists:
                db.execute(text("INSERT INTO tag_source_input_blobs VALUES (:digest,:data)"),
                           {"digest": digest, "data": encoded[digest]})
                exists.add(digest)
            db.execute(text("""
                UPDATE tag_source_input_pages SET data_json='',blob_digest=:digest
                WHERE build_id=:id AND ordinal=:ordinal
            """), {"digest": digest, "id": previous["build_id"], "ordinal": index})
    new = [{"digest": digest, "data": page} for digest, page in encoded.items() if digest not in exists]
    if new:
        db.execute(text("INSERT INTO tag_source_input_blobs VALUES (:digest,:data)"), new)
    db.execute(text("""
        INSERT INTO tag_source_input_pages(build_id,ordinal,data_json,blob_digest) VALUES (:id,:ordinal,'',:digest)
    """), [{"id": build_id, "ordinal": index, "digest": digest} for index, digest in enumerate(digests)])
