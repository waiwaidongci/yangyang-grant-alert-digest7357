"""Rank newly eligible grants and reconcile changes to previously delivered grants."""
from collections import Counter
from datetime import timedelta

from . import notices, profiles


DETAIL_FIELDS = ("title", "description", "region", "topics", "deadline", "max_amount", "applicants")


def opportunity(record):
    return {name: record[name] for name in DETAIL_FIELDS}


def source(record):
    return {field: record[field] for field in ("grant", "version", "effective", "publisher", "checksum")}


def score(record, profile, as_of):
    topics = set(record["topics"])
    core = sorted(topics & set(profile["topics"]))
    priority = sorted(topics & set(profile["priority_topics"]))
    age = notices.timestamp(record["deadline"], "deadline") - notices.timestamp(as_of, "as_of")
    points = len(core) * 5 + len(priority) * 7
    nearby = record["region"] in profile["regions"]
    if nearby:
        points += 4
    soon = age <= timedelta(days=7)
    if soon:
        points += 3
    return {"points": points, "matched_topics": core, "priority_topics": priority, "local": nearby, "due_within_week": soon}


def discovery(record, profile, as_of):
    return {"kind": "new", **source(record), "opportunity": opportunity(record),
            "ranking": score(record, profile, as_of)}


def change(record, old, profile, as_of):
    if old["version"] >= record["version"] or old["kind"] == "withdrawal":
        return None
    base = {"previous_version": old["version"], **source(record)}
    if record["state"] == "withdrawn":
        return {"kind": "withdrawal", **base, "reason": record["reason"]}
    facts = opportunity(record)
    before = old.get("opportunity", {})
    moved = [name for name in DETAIL_FIELDS if before.get(name) != facts[name]]
    barriers = profiles.eligibility(profile, record, as_of)
    display = {field: facts[field] for field in ("title", "region", "deadline", "max_amount")}
    return {"kind": "correction", **base, "changed_fields": moved,
            "eligible_now": not barriers, "eligibility_flags": barriers, "opportunity": facts,
            "summary": display}


def sort_key(item):
    view = item["opportunity"]
    return (-item["ranking"]["points"], view["deadline"], item["grant"])


def changes_key(item):
    return (0 if item["kind"] == "withdrawal" else 1, item["effective"], item["grant"])


def plan(records, profile, seen, as_of, allow_new=True):
    rejected = Counter()
    corrections = []
    fresh = []
    for record in records:
        previous = seen.get(record["grant"])
        if previous:
            item = change(record, previous, profile, as_of)
            if item:
                corrections.append(item)
            else:
                rejected["already-delivered"] += 1
            continue
        barriers = profiles.eligibility(profile, record, as_of)
        if barriers:
            rejected.update(barriers)
            continue
        fresh.append(discovery(record, profile, as_of))
    fresh.sort(key=sort_key)
    corrections.sort(key=changes_key)
    limited = fresh[:profile["max_items"]] if allow_new else []
    return {"items": corrections + limited, "not_selected": len(fresh) - len(limited),
            "eligible_new": len(fresh), "corrections": sum(row["kind"] == "correction" for row in corrections),
            "withdrawals": sum(row["kind"] == "withdrawal" for row in corrections),
            "excluded": dict(sorted(rejected.items()))}


def explanations(records, profile, seen, as_of):
    rows = []
    for record in records:
        previous = seen.get(record["grant"])
        if previous:
            event = change(record, previous, profile, as_of)
            rows.append({"grant": record["grant"], "version": record["version"],
                         "state": event["kind"] if event else "delivered", "previous_version": previous["version"]})
            continue
        flags = profiles.eligibility(profile, record, as_of)
        if flags:
            rows.append({"grant": record["grant"], "version": record["version"], "state": "excluded", "flags": flags})
        else:
            rows.append({"grant": record["grant"], "version": record["version"], "state": "eligible",
                         "ranking": score(record, profile, as_of)})
    return rows


def record_sort_key(record, profile, as_of):
    """Order raw edition records exactly like discovery cards."""
    return (-score(record, profile, as_of)["points"], record["deadline"], record["grant"])


def priority_sort_key(item):
    # Withdrawals stay ahead of corrections; merge reissues travel with the
    # priority update batch instead of consuming the new-entry quota.
    rank = 0 if item.get("kind") == "withdrawal" else 1
    return (rank, item.get("effective", ""), item.get("grant", ""))


def plan_with_groups(records, profile, seen, as_of, allow_new, member_of, groups):
    """Plan a digest with active entry-merge groups over the same delivery state.

    ``member_of`` maps every grouped entry id to its merge id; ``groups`` maps a
    merge id to its sorted entry ids.  Delivery receipts stay keyed by the real
    entry (grant id), so splitting a merge simply removes this overlay.
    """
    rejected = Counter()
    priority = []
    fresh = []
    decisions = []
    by_id = {record["grant"]: record for record in records}

    def barriers_of(record):
        return profiles.eligibility(profile, record, as_of)

    def best_qualified(members):
        candidates = [by_id[entry] for entry in members
                      if entry in by_id and not barriers_of(by_id[entry])]
        if not candidates:
            return None
        candidates.sort(key=lambda record: record_sort_key(record, profile, as_of))
        return candidates[0]

    # Entries outside any merge keep the original per-entry rules verbatim.
    for record in records:
        if record["grant"] in member_of:
            continue
        previous = seen.get(record["grant"])
        if previous:
            item = change(record, previous, profile, as_of)
            if item:
                priority.append(item)
            else:
                rejected["already-delivered"] += 1
            continue
        barriers = barriers_of(record)
        if barriers:
            rejected.update(barriers)
            continue
        fresh.append(discovery(record, profile, as_of))

    for merge_id, members in groups.items():
        members = list(members)
        delivered = [entry for entry in members if entry in seen]

        if not delivered:
            # Nobody received any entry of this funding: recommend at most the
            # single highest-scoring qualified entry.
            winner = best_qualified(members)
            if winner is None:
                for entry in members:
                    record = by_id.get(entry)
                    if record is not None:
                        rejected.update(barriers_of(record))
                decisions.append({"merge_id": merge_id, "outcome": "no-qualified", "entries": members})
                continue
            card = discovery(winner, profile, as_of)
            card["merge_id"] = merge_id
            card["merge_role"] = "recommended"
            card["merge"] = {"merge_id": merge_id, "role": "recommended",
                            "entries": members, "entry": winner["grant"]}
            fresh.append(card)
            for entry in members:
                if entry == winner["grant"]:
                    continue
                record = by_id.get(entry)
                if record is None:
                    rejected["merge-entry-unpublished"] += 1
                else:
                    barriers = barriers_of(record)
                    if barriers:
                        rejected.update(barriers)
                    else:
                        rejected["merged-duplicate"] += 1
            decisions.append({"merge_id": merge_id, "outcome": "recommend",
                             "entry": winner["grant"],
                             "points": score(winner, profile, as_of)["points"], "entries": members})
            continue

        # At least one real entry has been delivered to this subscriber.  Build
        # the ordinary change/withdrawal events for those delivered entries.
        group_updates = []
        withdrawal_entries = []
        for entry in delivered:
            record = by_id.get(entry)
            if record is None:
                rejected["already-delivered"] += 1
                continue
            item = change(record, seen[entry], profile, as_of)
            if item is None:
                rejected["already-delivered"] += 1
                continue
            group_updates.append((entry, item))
            if item["kind"] == "withdrawal":
                withdrawal_entries.append(entry)

        if not withdrawal_entries:
            priority.extend(item for _, item in group_updates)
            decisions.append({"merge_id": merge_id, "outcome": "held",
                             "entries": members, "delivered": delivered})
            continue

        # A received entry is withdrawn.  Fallback ladder for the whole merge:
        # 1. keep using an already delivered and still qualified entry;
        # 2. otherwise reissue the highest-scoring qualified entry;
        # 3. only when nothing usable remains, send the withdrawal notice.
        continued = None
        continued_record = None
        for entry in delivered:
            record = by_id.get(entry)
            if record is not None and not barriers_of(record):
                key = record_sort_key(record, profile, as_of)
                if continued_record is None or key < record_sort_key(continued_record, profile, as_of):
                    continued, continued_record = entry, record

        if continued is not None:
            for _, item in group_updates:
                if item["kind"] != "withdrawal":
                    priority.append(item)
            decisions.append({"merge_id": merge_id, "outcome": "continue-delivered",
                              "entry": continued, "withdrawn": withdrawal_entries,
                              "entries": members, "delivered": delivered})
            continue

        replacement = best_qualified(members)
        if replacement is not None:
            card = discovery(replacement, profile, as_of)
            card["merge_id"] = merge_id
            card["merge_role"] = "replacement"
            card["replacement_for"] = list(withdrawal_entries)
            card["merge"] = {"merge_id": merge_id, "role": "replacement", "entries": members,
                             "entry": replacement["grant"], "replacement_for": withdrawal_entries}
            priority.append(card)
            for _, item in group_updates:
                if item["kind"] != "withdrawal":
                    priority.append(item)
            decisions.append({"merge_id": merge_id, "outcome": "reissue",
                              "entry": replacement["grant"], "replacement_for": withdrawal_entries,
                              "entries": members, "delivered": delivered})
            continue

        priority.extend(item for _, item in group_updates)
        decisions.append({"merge_id": merge_id, "outcome": "withdraw",
                          "withdrawn": withdrawal_entries, "entries": members, "delivered": delivered})

    priority.sort(key=priority_sort_key)
    fresh.sort(key=sort_key)
    limited = fresh[:profile["max_items"]] if allow_new else []
    return {"items": priority + limited,
            "not_selected": len(fresh) - len(limited),
            "eligible_new": len(fresh),
            "corrections": sum(row["kind"] == "correction" for row in priority),
            "withdrawals": sum(row["kind"] == "withdrawal" for row in priority),
            "excluded": dict(sorted(rejected.items())),
            "merge_decisions": decisions}


def stats(items):
    counts = Counter(item["kind"] for item in items)
    newest_version = {}
    for item in items:
        name = item["grant"]
        newest_version[name] = max(newest_version.get(name, 0), item["version"])
    return {"new": counts["new"], "corrections": counts["correction"],
            "withdrawals": counts["withdrawal"], "latest_versions": newest_version}


def load_distribution(items):
    grants_by_topic = Counter()
    grants_by_region = Counter()
    for event in items:
        if event["kind"] == "withdrawal":
            continue
        snapshot = event["opportunity"]
        grants_by_topic.update(snapshot["topics"])
        grants_by_region[snapshot["region"]] += 1
    return {"topics": dict(sorted(grants_by_topic.items())), "regions": dict(sorted(grants_by_region.items()))}


def live_item(entry, grant, profile, as_of):
    if grant is None or entry["version"] > grant["version"]:
        return None
    if grant["state"] == "withdrawn":
        return {"kind": "withdrawal", **source(grant), "reason": grant["reason"]}
    if grant["deadline"] <= as_of:
        return None
    if grant["version"] > entry["version"]:
        return change(grant, entry, profile, as_of)
    return entry


def audit_item(entry, current, as_of):
    if current is None:
        state = "unpublished"
    elif current["state"] == "withdrawn":
        state = "withdrawn"
    elif current["deadline"] <= as_of:
        state = "closed"
    else:
        state = "current" if current["version"] == entry["version"] else "superseded"
    return {"grant": entry["grant"], "delivered_version": entry["version"],
            "current_version": current["version"] if current else None, "state": state}
