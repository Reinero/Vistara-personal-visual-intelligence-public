"""Strict, replayable member-batch formats and owner graph checks."""

from pvi_core.kernel.manual_albums import MAX_MEMBERS, identity, member_at, state_at
from pvi_core.kernel.tag_types import checked, require

CODE = "MEMBER_BATCH_CORRUPT"
KIND = "collections.manual_members"
GOOD = {"SUCCESS", "NO_CHANGE"}


def read_batch(row):
    value = dict(row)
    data = checked(value["command_json"], value["command_checksum"])
    require(
        isinstance(data, dict)
        and set(data)
        == {
            "format_version",
            "operation",
            "album_id",
            "album_revision_at_accept",
            "selection_id",
            "snapshot_checksum",
        },
        CODE,
    )
    require(
        type(data["format_version"]) is int
        and data["format_version"] == 1
        and data["operation"] in ("ADD", "REMOVE"),
        CODE,
    )
    require(type(data["album_revision_at_accept"]) is int and data["album_revision_at_accept"] >= 1, CODE)
    require(
        all(identity(value[k]) for k in ("batch_id", "album_id", "selection_id"))
        and all(data[k] == value[k] for k in ("album_id", "selection_id")),
        CODE,
    )
    require(type(value["revision"]) is int and value["revision"] >= 1, CODE)
    value["command"] = data
    return value


def read_attempt(row):
    value = dict(row)
    data = checked(value["targets_json"], value["checksum"])
    require(
        isinstance(data, dict)
        and set(data)
        == {"format_version", "attempt_id", "batch_id", "album_id", "album_revision_at_start", "targets"},
        CODE,
    )
    require(
        type(data["format_version"]) is int
        and data["format_version"] == 1
        and type(data["album_revision_at_start"]) is int
        and data["album_revision_at_start"] >= 1,
        CODE,
    )
    require(
        all(identity(data[k]) for k in ("attempt_id", "batch_id", "album_id"))
        and all(data[k] == value[k] for k in ("attempt_id", "batch_id")),
        CODE,
    )
    require(type(value["sequence"]) is int and value["sequence"] >= 1 and identity(value["job_id"]), CODE)
    require(value["retry_of_attempt_id"] is None or identity(value["retry_of_attempt_id"]), CODE)
    targets = data["targets"]
    require(isinstance(targets, list) and 0 < len(targets) <= 10000, CODE)
    seen, last = set(), -1
    for target in targets:
        require(
            isinstance(target, dict)
            and set(target) == {"ordinal", "asset_id"}
            and identity(target["asset_id"])
            and target["asset_id"] not in seen
            and type(target["ordinal"]) is int
            and last < target["ordinal"] < 10000,
            CODE,
        )
        seen.add(target["asset_id"])
        last = target["ordinal"]
    value["data"] = data
    return value


def read_result(row):
    data = checked(row["data_json"], row["checksum"])
    require(
        isinstance(data, dict)
        and set(data)
        == {
            "format_version",
            "attempt_id",
            "batch_id",
            "album_id",
            "asset_id",
            "outcome",
            "reason_code",
            "event_id",
            "created_at",
            "album_revision_before",
            "album_revision_after",
        },
        CODE,
    )
    require(type(data["format_version"]) is int and data["format_version"] == 1, CODE)
    require(all(identity(data[k]) for k in ("attempt_id", "batch_id", "album_id", "asset_id")), CODE)
    require(
        all(
            data[k] == row[k]
            for k in ("attempt_id", "asset_id", "batch_id", "outcome", "reason_code", "event_id")
        ),
        CODE,
    )
    require(data["outcome"] in ("SUCCESS", "NO_CHANGE", "SKIPPED", "FAILED"), CODE)
    require(identity(data["event_id"]) if data["outcome"] == "SUCCESS" else data["event_id"] is None, CODE)
    codes = {
        "SUCCESS": {None},
        "NO_CHANGE": {None},
        "FAILED": {"ITEM_IO_ERROR"},
        "SKIPPED": {
            "HIDDEN",
            "FILE_UNAVAILABLE",
            "CONTENT_CHANGED",
            "LIBRARY_DISABLED",
            "FILE_CONTEXT_CHANGED",
        },
    }
    require(
        isinstance(data["reason_code"], (str, type(None))) and data["reason_code"] in codes[data["outcome"]],
        CODE,
    )
    require(
        all(type(data[k]) is int and data[k] >= 1 for k in ("album_revision_before", "album_revision_after")),
        CODE,
    )
    require(isinstance(data["created_at"], str) and data["created_at"], CODE)
    return data


def validate_graph(batch, selection, snapshot, attempts, results, history):
    command = batch["command"]
    usage = selection.get("usage")
    require(
        usage
        and usage["owner"] == "collections.manual_members"
        and usage["batch_id"] == batch["batch_id"]
        and usage["command_checksum"] == batch["command_checksum"]
        and command["snapshot_checksum"] == selection["snapshot_checksum"],
        CODE,
    )
    require(
        history["album"]["album_id"] == batch["album_id"]
        and selection["selection_id"] == batch["selection_id"],
        CODE,
    )
    if snapshot["format_version"] == 2:
        require(
            command["operation"] == "REMOVE"
            and snapshot["purpose"] == "MEMBER_REMOVE"
            and snapshot["album_id"] == batch["album_id"]
            and snapshot["album_revision"] == command["album_revision_at_accept"],
            CODE,
        )
    else:
        require(snapshot["format_version"] == 1, CODE)
    original = {i["asset_id"]: (n, i) for n, i in enumerate(snapshot["items"])}
    require(attempts and original, CODE)
    grouped = {}
    for result in results:
        require(result["batch_id"] == batch["batch_id"] and result["album_id"] == batch["album_id"], CODE)
        group = grouped.setdefault(result["attempt_id"], {})
        require(result["asset_id"] not in group, CODE)
        group[result["asset_id"]] = result
    effective, previous, prior_targets, prior_results = {}, None, {}, {}
    prior_end = 0
    seen_attempts, seen_jobs, seen_events = set(), set(), set()
    for sequence, attempt in enumerate(attempts, 1):
        aid = attempt["attempt_id"]
        data = attempt["data"]
        require(
            attempt["batch_id"] == batch["batch_id"]
            and data["album_id"] == batch["album_id"]
            and attempt["sequence"] == sequence
            and aid not in seen_attempts
            and attempt["job_id"] not in seen_jobs,
            CODE,
        )
        targets = {t["asset_id"]: t for t in data["targets"]}
        require(all(a in original and t["ordinal"] == original[a][0] for a, t in targets.items()), CODE)
        start = data["album_revision_at_start"]
        require(start <= history["album"]["revision"] and state_at(history, start) == "ACTIVE", CODE)
        if command["operation"] == "ADD":
            # Acceptance/retry reserves worst-case new membership before any
            # eligibility skip. Check the historical start, not today's album.
            existing_count = history["member_counts"][start - 1]
            additions = sum(not member_at(history, asset, start) for asset in targets)
            require(existing_count + additions <= MAX_MEMBERS, CODE)
        if previous is None:
            require(
                attempt["retry_of_attempt_id"] is None
                and set(targets) == set(original)
                and start == command["album_revision_at_accept"],
                CODE,
            )
        else:
            expected = {
                a: t
                for a, t in prior_targets.items()
                if a not in prior_results
                or (
                    prior_results[a]["outcome"] == "FAILED"
                    and prior_results[a]["reason_code"] == "ITEM_IO_ERROR"
                )
            }
            require(
                attempt["retry_of_attempt_id"] == previous["attempt_id"]
                and targets == expected
                and start >= prior_end,
                CODE,
            )
        job = attempt["job"]
        require(
            job["kind"] == KIND
            and isinstance(job["payload"], dict)
            and job["payload"] == {"payload_version": 1, "batch_id": batch["batch_id"], "attempt_id": aid}
            and type(job["payload"]["payload_version"]) is int,
            CODE,
        )
        require(
            job["state"] in {"QUEUED", "RUNNING", "SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"}
            and (sequence == len(attempts) or job["state"] not in {"QUEUED", "RUNNING"}),
            CODE,
        )
        require(type(job["cancel_requested"]) is int and job["cancel_requested"] in (0, 1), CODE)
        if job["state"] in {"QUEUED", "SUCCEEDED", "PARTIAL"}:
            require(not job["cancel_requested"], CODE)
        current = grouped.get(aid, {})
        target_ids = list(targets)
        require(set(current) <= set(targets) and set(current) == set(target_ids[: len(current)]), CODE)
        revision = start
        for asset in target_ids[: len(current)]:
            result = current[asset]
            require(
                result["album_revision_before"] == revision and state_at(history, revision) == "ACTIVE", CODE
            )
            after = result["album_revision_after"]
            if result["outcome"] in GOOD:
                require(effective.get(asset, {}).get("outcome") not in GOOD, CODE)
            if result["outcome"] == "SUCCESS":
                require(after in history["events"] and after - revision in (1, 2), CODE)
                event = history["events"][after]
                require(
                    event["event_id"] == result["event_id"]
                    and event["event_id"] not in seen_events
                    and event["kind"] == command["operation"]
                    and event["asset_id"] == asset
                    and event["sha256"] == original[asset][1]["sha256"]
                    and event["member_batch_id"] == batch["batch_id"]
                    and event["attempt_id"] == aid,
                    CODE,
                )
                if after - revision == 2:
                    normalization = history["events"][revision + 1]
                    require(command["operation"] == "ADD" and normalization["kind"] == "MOVE", CODE)
                    if normalization["format_version"] == 2:
                        require(normalization["action"] == "NORMALIZE", CODE)
                    else:
                        require(
                            [i["asset_id"] for i in normalization["before"]]
                            == [i["asset_id"] for i in normalization["after"]],
                            CODE,
                        )
                seen_events.add(event["event_id"])
            else:
                require(after == revision, CODE)
                if result["outcome"] == "NO_CHANGE":
                    require(member_at(history, asset, revision) == (command["operation"] == "ADD"), CODE)
            revision = after
        progress = job["checkpoint"]
        require(isinstance(progress, dict), CODE)
        if progress:
            require(
                progress.get("stage") == command["operation"]
                and type(progress.get("processed")) is int
                and progress["processed"] == len(current)
                and type(progress.get("total")) is int
                and progress["total"] == len(targets),
                CODE,
            )
        else:
            require(not current, CODE)
        effective.update(current)
        good = sum(r["outcome"] in GOOD for r in effective.values())
        if job["state"] == "SUCCEEDED":
            require(len(effective) == len(original) and good == len(original), CODE)
        elif job["state"] == "PARTIAL":
            require(len(effective) == len(original) and 0 < good < len(original), CODE)
        previous, prior_targets, prior_results, prior_end = attempt, targets, current, revision
        seen_attempts.add(aid)
        seen_jobs.add(attempt["job_id"])
    require(set(grouped) <= seen_attempts, CODE)
    return seen_events
