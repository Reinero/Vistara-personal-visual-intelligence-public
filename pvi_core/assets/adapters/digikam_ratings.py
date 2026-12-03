"""Resolve a single display rating from personal and read-only source data."""

from sqlalchemy import text

SOURCE_SCORES = """
    FROM digikam_import_assets m
    JOIN digikam_import_ratings r USING(library_id,image_id)
    JOIN libraries l ON l.library_id=m.library_id
    JOIN asset_files source_file
        ON source_file.file_id=m.file_id AND source_file.asset_id=m.asset_id
        AND source_file.library_id=m.library_id
    WHERE l.enabled=1 AND l.retired_at IS NULL AND source_file.status='AVAILABLE'
"""

EFFECTIVE_SCORE = f"""
    CASE WHEN json_type(o.data_json,'$.rating') IS NOT NULL
         THEN json_extract(o.data_json,'$.rating')
         ELSE (SELECT CASE WHEN min(r.rating)=max(r.rating) THEN min(r.rating) END
               {SOURCE_SCORES} AND m.asset_id=a.asset_id)
    END
"""


def source_ratings(tx, asset_id):
    return tx.connection.execute(text(f"""
        SELECT DISTINCT r.rating {SOURCE_SCORES} AND m.asset_id=:asset ORDER BY r.rating DESC
    """), {"asset": asset_id}).scalars().all()


def rating_state(tx, event):
    ratings = source_ratings(tx, event["asset_id"])
    if "rating" in event:
        origin, value = ("cleared" if event["rating"] is None else "pvi"), event["rating"]
    elif len(ratings) == 1:
        origin, value = "digikam", ratings[0]
    else:
        origin, value = ("conflict" if ratings else "unrated"), None
    return {"rating": value, "rating_origin": origin, "digikam_ratings": ratings}
