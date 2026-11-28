import threading

import pytest
from test_manual_albums_contract import accept, album, album_get, filled, members, pool, select

from pvi_core.assets.selection_types import MemberSelectionInput


@pytest.mark.parametrize("kind", ["batch", "selection"])
def test_disable_cause_survives_worker_with_reenabled_or_stale_module_configuration(
    container, client, source, kind
):
    container.settings.modules.collections = True
    if kind == "batch":
        ids = pool(container, client, source)
        value = album(client)
        created = accept(client, value, select(container, client, ids))
    else:
        value, ids = filled(container, client, source)
        current = album_get(client, value)
        page = members(client, value)
        data = MemberSelectionInput.model_validate(
            {
                "album_id": value["album_id"],
                "expected_album_revision": current["revision"],
                "scope": "ALL_MEMBERS",
                "expected_store_id": page["store_id"],
                "expected_catalog_revision": page["catalog_revision"],
            }
        ).model_dump()
        with container.store.write() as tx:
            created = container.selections.prepare_member(tx, data)
    job = container.jobs.claim("paused-before-disable")
    assert job["job_id"] == created["job_id"]
    container.settings.modules.collections = False
    container.manual_member_batches.reconcile()
    container.selections.reconcile_members()
    container.settings.modules.collections = True
    if kind == "batch":
        container.manual_member_batches.run(job, threading.Event())
    else:
        container.selections.run(job, threading.Event())
    with container.store.read() as tx:
        final = container.jobs.get(tx, job["job_id"])
        assert final["state"] == "CANCELLED"
        assert final["error"]["code"] == "MODULE_DISABLED"
