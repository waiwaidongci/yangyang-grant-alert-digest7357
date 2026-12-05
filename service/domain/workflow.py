"""Expose publication, personal selection, delivery receipts and live inbox actions."""
from . import delivery, merges, notices, profiles, ranking


def configure(db):
    notices.configure(db)
    profiles.configure(db)
    delivery.configure(db)
    merges.configure(db)


def publish(db, data):
    return notices.publication(db, data, "active")


def withdraw(db, data):
    return notices.publication(db, data, "withdrawn")


def read_notice(db, data):
    identifier = notices.key(data.get("grant"), "grant")
    time = notices.now_value(data)
    rows = notices.current(db, time, identifier)
    if not rows:
        return {"grant": identifier, "state": "unpublished", "as_of": time}
    latest = rows[0]
    if latest["state"] == "active" and latest["deadline"] <= time:
        latest["state"] = "closed"
    result = {**latest, "as_of": time}
    merge_id = merges.merge_for_entry(db, identifier)
    if merge_id is not None:
        _, groups = merges.load_groups(db)
        result["merge_id"] = merge_id
        result["merge_entries"] = groups.get(merge_id, [identifier])
    return result


def grant_history(db, data):
    result = notices.history(db, data)
    merge_id = merges.merge_for_entry(db, result["grant"])
    if merge_id is not None:
        _, groups = merges.load_groups(db)
        result["merge_id"] = merge_id
        result["merge_entries"] = groups.get(merge_id, [result["grant"]])
    return result


def preview(db, data):
    profile = profiles.read(db, data)
    time = notices.now_value(data)
    return delivery.current_plan(db, profile, time)


def explain(db, data):
    profile = profiles.read(db, data)
    moment = notices.now_value(data)
    if not profile["active"]:
        return {"subscriber": profile["subscriber"], "active": False, "decisions": []}
    records = notices.current(db, moment)
    historic = delivery.seen(db, profile["subscriber"])
    return {"subscriber": profile["subscriber"], "active": True, "decisions": ranking.explanations(
        records, profile, historic, moment,
    )}


def audit_receipt(db, data):
    received = delivery.receipt(db, data)
    time = notices.now_value(data)
    live = {row["grant"]: row for row in notices.current(db, time)}
    output = [ranking.audit_item(item, live.get(item["grant"]), time) for item in received["items"]]
    return {"digest": received["digest"], "subscriber": received["subscriber"], "as_of": time, "items": output}


def inbox(db, data):
    profile = profiles.read(db, data)
    time = notices.now_value(data)
    delivered = delivery.latest_items(db, profile["subscriber"]) if profile["active"] else []
    items = merges.inbox_items(db, profile, time, delivered)
    return {"subscriber": profile["subscriber"], "active": profile["active"], "as_of": time, "items": items}


def open_notices(db, data):
    when = notices.now_value(data)
    region = data.get("region")
    if region is not None:
        region = notices.key(region, "region")
    result = {"as_of": when, "notices": notices.read_open(db, when, region)}
    member_of, _ = merges.load_groups(db)
    if member_of:
        for row in result["notices"]:
            merge_id = member_of.get(row["grant"])
            if merge_id is not None:
                row["merge_id"] = merge_id
    return result


def correction_queue(db, data):
    profile = profiles.read(db, data)
    time = notices.now_value(data)
    report = delivery.current_plan(db, profile, time)
    updates = [item for item in report["items"] if item["kind"] in ("correction", "withdrawal")]
    return {"subscriber": profile["subscriber"], "as_of": time, "updates": updates,
            "corrections": report["corrections"], "withdrawals": report["withdrawals"]}


def digest_breakdown(db, data):
    receipt = delivery.receipt(db, data)
    return {"digest": receipt["digest"], "subscriber": receipt["subscriber"],
            **ranking.stats(receipt["items"]), **ranking.load_distribution(receipt["items"])}


def estimate_audience(db, data):
    identifier = notices.key(data.get("grant"), "grant")
    time = notices.now_value(data)
    editions = notices.current(db, time, identifier)
    if not editions:
        return {"grant": identifier, "state": "unpublished", "subscribers": []}
    current = editions[0]
    audience = list(profiles.audience(db, current, time))
    return {"grant": identifier, "revision": current["version"], "state": current["state"],
            "subscribers": audience, "count": len(audience)}


def inbox_reconciliation(db, data):
    current = inbox(db, data)
    latest = delivery.grants_delivered(db, data)
    old = {entry["grant"]: entry for entry in latest["items"]}
    live = {entry["grant"]: entry for entry in current["items"]}
    changes = []
    for grant, prior in old.items():
        newest = live.get(grant)
        if newest is None:
            status = "inactive" if not current["active"] else "not-current"
        else:
            status = "same" if prior["version"] == newest["version"] else newest["kind"]
        changes.append({"grant": grant, "delivered_version": prior["version"],
                        "live_version": newest["version"] if newest else None, "state": status})
    return {"subscriber": current["subscriber"], "as_of": current["as_of"], "status": changes}


def subscriber_delivery_status(db, data):
    profile = profiles.read(db, data)
    moment = notices.now_value(data)
    slot = profiles.slot(profile, moment)
    return {"subscriber": profile["subscriber"], "slot": slot, "cadence": profile["cadence"],
            "profile_version": profile["version"], "used": delivery.slot_used(db, profile["subscriber"], slot)}


ACTIONS = {
    "publish_grant": publish,
    "withdraw_grant": withdraw,
    "read_grant": read_notice,
    "grant_editions": grant_history,
    "publication_changes": notices.period,
    "available_grants": open_notices,
    "save_subscription": profiles.save,
    "read_subscription": profiles.read,
    "list_subscriptions": profiles.directory,
    "compare_subscription": profiles.compare,
    "preview_digest": preview,
    "explain_grant_matches": explain,
    "estimate_grant_audience": estimate_audience,
    "deliver_digest": delivery.deliver,
    "digest_receipt": delivery.receipt,
    "delivery_history": delivery.history,
    "subscription_ledger": delivery.subscription_ledger,
    "subscriber_delivery_status": subscriber_delivery_status,
    "delivered_grants": delivery.grants_delivered,
    "digest_breakdown": digest_breakdown,
    "audit_digest_sources": audit_receipt,
    "current_inbox": inbox,
    "reconcile_inbox": inbox_reconciliation,
    "pending_updates": correction_queue,
    # Duplicate-entry merge management (canonical names plus short aliases).
    "merge_grant_entries": merges.merge,
    "split_grant_merge": merges.split,
    "list_grant_merges": merges.directory,
    "read_grant_merge": merges.read_group,
    "merge_entries": merges.merge,
    "merge_grants": merges.merge,
    "merge_announcements": merges.merge,
    "merge_notices": merges.merge,
    "merge_duplicate_grants": merges.merge,
    "merge_duplicates": merges.merge,
    "merge_duplicate_entries": merges.merge,
    "confirm_grant_duplicates": merges.merge,
    "group_grant_entries": merges.merge,
    "link_grant_entries": merges.merge,
    "merge_grant": merges.merge,
    "split_grant_entries": merges.split,
    "split_entries": merges.split,
    "split_merge": merges.split,
    "split_duplicate_merge": merges.split,
    "split_duplicate_entries": merges.split,
    "split_announcement_merge": merges.split,
    "unmerge_grant_entries": merges.split,
    "undo_merge": merges.split,
    "dissolve_merge": merges.split,
    "ungroup_grant_entries": merges.split,
    "split_grant": merges.split,
    "remove_grant_merge": merges.split,
    "delete_grant_merge": merges.split,
    "grant_merges": merges.directory,
    "list_merge_groups": merges.directory,
    "merge_groups": merges.directory,
    "get_grant_merge": merges.read_group,
    "read_merge_group": merges.read_group,
    "merge_detail": merges.read_group,
}

# Module-level entry points mirroring the existing workflow.<action> style.
merge_grant_entries = merges.merge
split_grant_merge = merges.split
list_grant_merges = merges.directory
read_grant_merge = merges.read_group

REPLAY_ACTIONS = (
    "publish_grant",
    "withdraw_grant",
    "merge_grant_entries",
    "split_grant_merge",
    "merge_entries",
    "merge_grants",
    "merge_announcements",
    "merge_notices",
    "merge_duplicate_grants",
    "merge_duplicates",
    "merge_duplicate_entries",
    "confirm_grant_duplicates",
    "group_grant_entries",
    "link_grant_entries",
    "merge_grant",
    "split_grant_entries",
    "split_entries",
    "split_merge",
    "split_duplicate_merge",
    "split_duplicate_entries",
    "split_announcement_merge",
    "unmerge_grant_entries",
    "undo_merge",
    "dissolve_merge",
    "ungroup_grant_entries",
    "split_grant",
    "remove_grant_merge",
    "delete_grant_merge",
)
