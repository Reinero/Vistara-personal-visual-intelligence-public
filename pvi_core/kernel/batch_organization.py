"""Pure immutable organization batch formats shared by runtime and backup."""

from pvi_core.kernel.tag_types import require

KIND = "assets.organization_batch"
CODE = "ORGANIZATION_BATCH_CORRUPT"
OUTCOMES = {"SUCCESS", "NO_CHANGE", "SKIPPED", "CONFLICT", "FAILED"}


def identity(value):
    return isinstance(value, str) and 0 < len(value) <= 128


def validate_command(data):
    require(isinstance(data, dict) and set(data) == {"operation", "favorite", "note"}, CODE)
    operation = data["operation"]
    require(operation in ("SET_FAVORITE", "REPLACE_NOTE", "CLEAR_NOTE"), CODE)
    if operation == "SET_FAVORITE":
        require(type(data["favorite"]) is bool and data["note"] is None, CODE)
    else:
        require(data["favorite"] is None, CODE)
        require(
            data["note"] is None
            if operation == "CLEAR_NOTE"
            else isinstance(data["note"], str) and len(data["note"]) <= 4000,
            CODE,
        )
    return data


def validate_attempt(data):
    require(
        isinstance(data, dict)
        and set(data) == {"format_version", "attempt_id", "batch_id", "mode", "targets"},
        CODE,
    )
    require(type(data["format_version"]) is int and data["format_version"] == 1, CODE)
    require(
        identity(data["attempt_id"]) and identity(data["batch_id"]) and data["mode"] in ("APPLY", "UNDO"),
        CODE,
    )
    require(isinstance(data["targets"], list) and 0 < len(data["targets"]) <= 10000, CODE)
    seen, ordinals = set(), set()
    previous = -1
    for target in data["targets"]:
        require(isinstance(target, dict) and set(target) == {"ordinal", "asset_id", "apply_event_id"}, CODE)
        require(identity(target["asset_id"]) and target["asset_id"] not in seen, CODE)
        require(
            type(target["ordinal"]) is int
            and 0 <= target["ordinal"] < 10000
            and target["ordinal"] not in ordinals
            and target["ordinal"] > previous,
            CODE,
        )
        require(
            target["apply_event_id"] is None
            if data["mode"] == "APPLY"
            else identity(target["apply_event_id"]),
            CODE,
        )
        seen.add(target["asset_id"])
        ordinals.add(target["ordinal"])
        previous = target["ordinal"]
    return data


def validate_item(data):
    require(
        isinstance(data, dict)
        and set(data)
        == {
            "format_version",
            "attempt_id",
            "batch_id",
            "asset_id",
            "mode",
            "outcome",
            "reason_code",
            "event_id",
            "created_at",
        },
        CODE,
    )
    require(type(data["format_version"]) is int and data["format_version"] == 1, CODE)
    require(all(identity(data[k]) for k in ("attempt_id", "batch_id", "asset_id")), CODE)
    require(
        data["mode"] in ("APPLY", "UNDO")
        and isinstance(data["outcome"], str)
        and data["outcome"] in OUTCOMES,
        CODE,
    )
    require(identity(data["event_id"]) if data["outcome"] == "SUCCESS" else data["event_id"] is None, CODE)
    require(
        data["reason_code"] is None
        or (
            identity(data["reason_code"])
            and all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for c in data["reason_code"])
        ),
        CODE,
    )
    # Version-one result reasons are an outcome contract, not arbitrary text.
    allowed_reasons = {
        "SUCCESS": {None},
        "NO_CHANGE": {None},
        "SKIPPED": {
            "HIDDEN",
            "FILE_UNAVAILABLE",
            "CONTENT_CHANGED",
            "LIBRARY_DISABLED",
            "FILE_CONTEXT_CHANGED",
        },
        "CONFLICT": {"REVISION_CONFLICT" if data["mode"] == "APPLY" else "UNDO_CONFLICT"},
        "FAILED": {"ITEM_IO_ERROR"},
    }
    require(data["reason_code"] in allowed_reasons[data["outcome"]], CODE)
    # UNDO always appends its own event; an external undo/edit is a conflict.
    require(not (data["mode"] == "UNDO" and data["outcome"] == "NO_CHANGE"), CODE)
    require(isinstance(data["created_at"], str) and bool(data["created_at"]), CODE)
    return data


def read_batch(row):
    from pvi_core.kernel.tag_types import checked

    value = dict(row)
    require(identity(value["batch_id"]) and identity(value["selection_id"]), CODE)
    require(
        type(value["revision"]) is int
        and value["revision"] >= 1
        and type(value["undo_started"]) is int
        and value["undo_started"] in (0, 1),
        CODE,
    )
    value["command"] = validate_command(checked(value["command_json"], value["command_checksum"]))
    return value


def read_attempt(row):
    from pvi_core.kernel.tag_types import checked

    value = dict(row)
    value["data"] = validate_attempt(checked(value["data_json"], value["checksum"]))
    require(all(value[k] == value["data"][k] for k in ("attempt_id", "batch_id", "mode")), CODE)
    require(type(value["ordinal"]) is int and value["ordinal"] >= 1, CODE)
    require(
        identity(value["job_id"])
        and (value["retry_of_attempt_id"] is None or identity(value["retry_of_attempt_id"])),
        CODE,
    )
    return value


def read_item(row):
    from pvi_core.kernel.tag_types import checked

    value = validate_item(checked(row["data_json"], row["checksum"]))
    require(
        all(
            value[k] == row[k] for k in ("attempt_id", "asset_id", "batch_id", "mode", "outcome", "event_id")
        ),
        CODE,
    )
    return value


def validate_graph(batch, usage, selection, snapshot, attempts, results, event_reader):
    """Shared relational rules; callers supply verified decoded rows and event reads."""
    require(
        usage
        and usage["owner"] == "assets.organization"
        and usage["batch_id"] == batch["batch_id"]
        and usage["selection_id"] == batch["selection_id"] == selection["selection_id"]
        and usage["command_checksum"] == batch["command_checksum"]
        and usage["snapshot_checksum"] == selection["snapshot_checksum"],
        CODE,
    )
    require(
        type(usage["accepted_selection_revision"]) is int
        and usage["accepted_selection_revision"] >= 1
        and selection["revision"] == usage["accepted_selection_revision"] + 1
        and not selection["cancel_requested"],
        CODE,
    )
    require(attempts, CODE)
    original = {item["asset_id"]: (i, item) for i, item in enumerate(snapshot)}
    grouped = {}
    for result in results:
        require(result["batch_id"] == batch["batch_id"], CODE)
        by_asset = grouped.setdefault(result["attempt_id"], {})
        require(result["asset_id"] not in by_asset, CODE)
        by_asset[result["asset_id"]] = result
    command = batch["command"]
    previous, prior_targets, prior_results = None, {}, {}
    apply_events, successful, seen_attempts, seen_jobs, seen_events = {}, set(), set(), set(), set()
    undo_seen = False
    effective = {"APPLY": {}, "UNDO": {}}
    for number, attempt in enumerate(attempts, 1):
        aid, mode = attempt["attempt_id"], attempt["mode"]
        require(
            attempt["batch_id"] == batch["batch_id"]
            and attempt["ordinal"] == number
            and aid not in seen_attempts
            and attempt["job_id"] not in seen_jobs
            and not (undo_seen and mode == "APPLY"),
            CODE,
        )
        targets = {t["asset_id"]: t for t in attempt["data"]["targets"]}
        require(
            all(
                asset in original and target["ordinal"] == original[asset][0]
                for asset, target in targets.items()
            ),
            CODE,
        )
        if previous and previous["mode"] == mode:
            expected = {
                a: t
                for a, t in prior_targets.items()
                if a not in prior_results
                or (
                    prior_results[a]["outcome"] == "FAILED"
                    and prior_results[a]["reason_code"] == "ITEM_IO_ERROR"
                )
            }
            require(attempt["retry_of_attempt_id"] == previous["attempt_id"] and targets == expected, CODE)
        elif mode == "APPLY":
            require(
                previous is None and attempt["retry_of_attempt_id"] is None and set(targets) == set(original),
                CODE,
            )
        else:
            require(attempt["retry_of_attempt_id"] is None and set(targets) == set(apply_events), CODE)
        if mode == "UNDO":
            undo_seen = True
            require(all(t["apply_event_id"] == apply_events.get(a) for a, t in targets.items()), CODE)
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
            and (number == len(attempts) or job["state"] not in {"QUEUED", "RUNNING"}),
            CODE,
        )
        current = grouped.get(aid, {})
        for asset, result in current.items():
            require(result["mode"] == mode and asset in targets, CODE)
            if result["outcome"] in {"SUCCESS", "NO_CHANGE"}:
                require((mode, asset) not in successful, CODE)
                successful.add((mode, asset))
            anchor = original[asset][1]
            before = {"favorite": False, "note": ""}
            if mode == "APPLY" and result["outcome"] in {"SUCCESS", "NO_CHANGE"}:
                if anchor["organization_event_id"]:
                    before = event_reader(anchor["organization_event_id"])
                    require(
                        before["asset_id"] == asset and before["revision"] == anchor["organization_revision"],
                        CODE,
                    )
                wanted = {
                    "favorite": command["favorite"]
                    if command["operation"] == "SET_FAVORITE"
                    else before["favorite"],
                    "note": before["note"]
                    if command["operation"] == "SET_FAVORITE"
                    else command["note"]
                    if command["operation"] == "REPLACE_NOTE"
                    else "",
                }
                if result["outcome"] == "NO_CHANGE":
                    require(all(before[k] == wanted[k] for k in ("favorite", "note")), CODE)
            if result["outcome"] == "SUCCESS":
                event = event_reader(result["event_id"])
                require(
                    result["event_id"] not in seen_events
                    and event["asset_id"] == asset
                    and event["kind"] == ("SET" if mode == "APPLY" else "UNDO"),
                    CODE,
                )
                expected_parent = (
                    anchor["organization_event_id"] if mode == "APPLY" else targets[asset]["apply_event_id"]
                )
                require(event["previous_event_id"] == expected_parent, CODE)
                if mode == "APPLY":
                    require(
                        event["revision"] == anchor["organization_revision"] + 1
                        and all(event[k] == wanted[k] for k in ("favorite", "note")),
                        CODE,
                    )
                    apply_events[asset] = event["event_id"]
                else:
                    applied = event_reader(expected_parent)
                    before_undo = (
                        event_reader(applied["previous_event_id"])
                        if applied["previous_event_id"]
                        else {"favorite": False, "note": ""}
                    )
                    require(
                        event["revision"] == applied["revision"] + 1
                        and all(event[k] == before_undo[k] for k in ("favorite", "note")),
                        CODE,
                    )
                seen_events.add(result["event_id"])
        checkpoint = job["checkpoint"]
        require(isinstance(checkpoint, dict), CODE)
        if checkpoint:
            require(
                checkpoint.get("stage") == mode
                and type(checkpoint.get("processed")) is int
                and checkpoint["processed"] == len(current)
                and type(checkpoint.get("total")) is int
                and checkpoint["total"] == len(targets),
                CODE,
            )
        else:
            require(not current, CODE)
        if job["state"] == "SUCCEEDED":
            require(
                len(current) == len(targets)
                and all(r["outcome"] in {"SUCCESS", "NO_CHANGE"} for r in current.values()),
                CODE,
            )
        effective[mode].update(current)
        phase_targets = set(original) if mode == "APPLY" else set(apply_events)
        phase_results = effective[mode]
        complete = set(phase_results) == phase_targets
        good = sum(r["outcome"] in {"SUCCESS", "NO_CHANGE"} for r in phase_results.values())
        if job["state"] == "SUCCEEDED":
            require(complete and good == len(phase_targets), CODE)
        elif job["state"] == "PARTIAL":
            require(complete and 0 < good < len(phase_targets), CODE)
        previous, prior_targets, prior_results = attempt, targets, current
        seen_attempts.add(aid)
        seen_jobs.add(attempt["job_id"])
    require(set(grouped) <= seen_attempts and bool(batch["undo_started"]) == undo_seen, CODE)
    return seen_events
