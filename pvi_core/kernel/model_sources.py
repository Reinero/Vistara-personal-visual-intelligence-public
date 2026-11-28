"""D1 deterministic identity; changing this algorithm requires explicit migration."""

from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5


def source_identity(tagger_id):
    key = {"pixai-tagger-v1.0": "pixai", "SmilingWolf-wd-swinv2-tagger-v3": "wd-swinv2"}.get(tagger_id)
    key = key or "legacy-" + sha256(tagger_id.encode("utf-8")).hexdigest()
    return str(uuid5(NAMESPACE_URL, "pvi:model-source:v1:" + key)), key


def singleton_definition(source_id, profile_id):
    return {
        "format_version": 1,
        "aggregation_version": 1,
        "members": [{"source_id": source_id, "profile_id": profile_id}],
        "conflict_groups": [],
    }
