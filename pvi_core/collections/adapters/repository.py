from sqlalchemy import text


class AlbumRecords:
    def rows(self, tx, identity=None):
        return [
            dict(r)
            for r in tx.connection.execute(
                text(
                    "SELECT * FROM albums"
                    + (" WHERE album_id=:id" if identity else "")
                    + " ORDER BY updated_at DESC, album_id DESC"
                ),
                {"id": identity},
            ).mappings()
        ]

    def save(self, tx, row, create):
        if create:
            tx.connection.execute(
                text(
                    "INSERT INTO albums VALUES(:album_id,:revision,:state,:definition_json,:checksum,:created_at,:updated_at)"
                ),
                row,
            )
        else:
            tx.connection.execute(
                text(
                    "UPDATE albums SET revision=:revision,state=:state,definition_json=:definition_json,checksum=:checksum,updated_at=:updated_at WHERE album_id=:album_id"
                ),
                row,
            )
        tx.connection.execute(
            text(
                "INSERT INTO album_revisions VALUES(:album_id,:revision,:state,:definition_json,:checksum,:updated_at)"
            ),
            row,
        )
