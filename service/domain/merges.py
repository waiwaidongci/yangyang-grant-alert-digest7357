"""Merge and split duplicate announcement entries of one funding.

A grant identifier (``grant_editions`` chain) is one 公告入口 (announcement
entry).  Operators confirm that several entries announce the same funding and
merge them into one group.  The group is only an overlay: delivery receipts and
digest bodies keep the real entry identifier, so splitting restores per-entry
deduplication and old receipts stay readable unchanged.
"""
from hashlib import sha256

from . import notices, profiles, ranking

ENTRY_FIELDS = ("entries", "entry_ids", "grants", "grant_ids", "notice_ids",
                "announcements", "duplicates", "duplicate_entries")
GROUP_FIELDS = ("merge_id", "merge", "group_id", "group", "identifier", "id", "grant")
REMOVE_FIELDS = ("remove", "remove_entries", "removed_entries", "split_entries")


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS grant_merge_groups(
            merge_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            note TEXT NOT NULL DEFAULT ''
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS grant_merge_entries(
            merge_id TEXT NOT NULL REFERENCES grant_merge_groups(merge_id),
            entry_id TEXT NOT NULL,
            position INTEGER NOT NULL,
            PRIMARY KEY(merge_id, entry_id)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS grant_merge_entries_entry ON grant_merge_entries(entry_id)")


def _pick(data, fields):
    for name in fields:
        if name in data and data[name] is not None:
            return data[name], name
    return None, None


def entry_list(data, field="entries", minimum=2):
    raw, source = _pick(data, ENTRY_FIELDS)
    if raw is None:
        raise ValueError("Merge requires entries: a list of at least two announcement identifiers")
    values = notices.keys(raw, source or field, maximum=12)
    if len(values) < minimum:
        raise ValueError("A merge needs at least two distinct announcement entries")
    return values


def group_id(data, entries=None, required=False):
    raw, _ = _pick(data, GROUP_FIELDS)
    if raw is not None:
        return notices.key(raw, "merge identifier"), False
    if entries is not None:
        digest = sha256("|".join(entries).encode("utf-8")).hexdigest()[:16]
        return f"merge-{digest}", True
    if required:
        raise ValueError("A merge identifier is required")
    return None, False


def load_groups(db):
    """Return ``(entry -> merge_id, merge_id -> [entry ids in order])``."""
    member_of = {}
    groups = {}
    rows = db.execute("""
        SELECT g.merge_id AS merge_id, e.entry_id AS entry_id, e.position AS position
        FROM grant_merge_groups g
        JOIN grant_merge_entries e ON e.merge_id = g.merge_id
        ORDER BY g.merge_id, e.position, e.entry_id
    """).fetchall()
    for row in rows:
        member_of[row["entry_id"]] = row["merge_id"]
        groups.setdefault(row["merge_id"], []).append(row["entry_id"])
    return member_of, groups


def group_result(db, merge_id, already=False):
    row = db.execute(
        "SELECT merge_id, created_at, note FROM grant_merge_groups WHERE merge_id=?",
        (merge_id,),
    ).fetchone()
    entries = [row["entry_id"] for row in db.execute(
        "SELECT entry_id FROM grant_merge_entries WHERE merge_id=? ORDER BY position, entry_id",
        (merge_id,),
    )]
    return {
        "merge_id": merge_id,
        "group_id": merge_id,
        "group": merge_id,
        "id": merge_id,
        "status": "merged",
        "state": "merged",
        "merged": True,
        "already": bool(already),
        "created": not already,
        "entries": entries,
        "entry_ids": list(entries),
        "entry_count": len(entries),
        "created_at": row["created_at"] if row else None,
        "note": row["note"] if row else "",
    }


def merge(db, data):
    """Confirm duplicate entries and group them under one merge identifier."""
    entries = entry_list(data)
    merge_id, generated = group_id(data, entries)
    note = data.get("note", data.get("reason", ""))
    if note is None:
        note = ""
    if not isinstance(note, str) or len(note.strip()) > 240:
        raise ValueError("Merge note needs at most 240 characters")
    note = note.strip()

    placeholders = ",".join("?" for _ in entries)
    for entry in entries:
        known = db.execute(
            "SELECT 1 FROM grant_editions WHERE grant_id=? LIMIT 1", (entry,),
        ).fetchone()
        if known is None:
            raise ValueError(f"Unknown announcement entry: {entry}")

    existing = db.execute(
        "SELECT merge_id FROM grant_merge_groups WHERE merge_id=?", (merge_id,),
    ).fetchone()
    linked = {
        row["entry_id"]: row["merge_id"]
        for row in db.execute(
            f"SELECT entry_id, merge_id FROM grant_merge_entries WHERE entry_id IN ({placeholders})",
            entries,
        )
    }
    if existing is not None:
        current = [row["entry_id"] for row in db.execute(
            "SELECT entry_id FROM grant_merge_entries WHERE merge_id=? ORDER BY position, entry_id",
            (merge_id,),
        )]
        if current == entries:
            # Retry of the same confirmation: exactly-once effect.
            return group_result(db, merge_id, already=True)
        raise ValueError("Merge identifier already groups a different set of entries")
    for entry in entries:
        owner = linked.get(entry)
        if owner is not None and owner != merge_id:
            raise ValueError(f"Entry {entry} already belongs to merge {owner}")

    db.execute("INSERT INTO grant_merge_groups(merge_id, note) VALUES(?,?)", (merge_id, note))
    for position, entry in enumerate(entries):
        db.execute(
            "INSERT INTO grant_merge_entries(merge_id, entry_id, position) VALUES(?,?,?)",
            (merge_id, entry, position),
        )
    result = group_result(db, merge_id)
    result["generated_id"] = generated
    return result


def split(db, data):
    """Undo a mistaken merge; entries become independent again."""
    merge_id, _ = group_id(data)
    if merge_id is None:
        # A split request may name the member entries instead of the group id.
        raw, _ = _pick(data, ENTRY_FIELDS)
        if raw is not None:
            wanted = notices.keys(raw, "entries", maximum=12)
            member_of, _ = load_groups(db)
            owners = {member_of[entry] for entry in wanted if entry in member_of}
            if len(owners) == 1 and all(entry in member_of for entry in wanted):
                merge_id = next(iter(owners))
    if merge_id is None:
        raise ValueError("A merge identifier is required")
    row = db.execute(
        "SELECT merge_id FROM grant_merge_groups WHERE merge_id=?", (merge_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"Unknown merge group: {merge_id}")
    entries = [row["entry_id"] for row in db.execute(
        "SELECT entry_id FROM grant_merge_entries WHERE merge_id=? ORDER BY position, entry_id",
        (merge_id,),
    )]

    raw, _ = _pick(data, REMOVE_FIELDS)
    if raw is not None:
        removed = notices.keys(raw, "entries", maximum=12)
        missing = [entry for entry in removed if entry not in entries]
        if missing:
            raise ValueError(f"Entries are not in merge {merge_id}: {', '.join(missing)}")
        for entry in removed:
            db.execute(
                "DELETE FROM grant_merge_entries WHERE merge_id=? AND entry_id=?",
                (merge_id, entry),
            )
        remaining = [entry for entry in entries if entry not in set(removed)]
        if not remaining:
            db.execute("DELETE FROM grant_merge_groups WHERE merge_id=?", (merge_id,))
        return {
            "merge_id": merge_id, "group_id": merge_id, "group": merge_id, "id": merge_id,
            "status": "split" if not remaining else "merged",
            "state": "split" if not remaining else "updated",
            "split": not remaining, "removed": removed,
            "entries": remaining, "entry_ids": remaining, "entry_count": len(remaining),
        }

    db.execute("DELETE FROM grant_merge_entries WHERE merge_id=?", (merge_id,))
    db.execute("DELETE FROM grant_merge_groups WHERE merge_id=?", (merge_id,))
    return {
        "merge_id": merge_id, "group_id": merge_id, "group": merge_id, "id": merge_id,
        "status": "split", "state": "split", "split": True,
        "removed": list(entries), "entries": list(entries), "entry_ids": list(entries),
        "entry_count": len(entries),
    }


def directory(db, data=None):
    """List active merge groups."""
    member_of, groups = load_groups(db)
    result = []
    seen_groups = set()
    rows = db.execute("""
        SELECT g.merge_id AS merge_id, g.created_at AS created_at, g.note AS note,
               e.entry_id AS entry_id
        FROM grant_merge_groups g
        LEFT JOIN grant_merge_entries e ON e.merge_id = g.merge_id
        ORDER BY g.created_at, g.merge_id, e.position, e.entry_id
    """).fetchall()
    for row in rows:
        gid = row["merge_id"]
        if gid not in seen_groups:
            seen_groups.add(gid)
            result.append({
                "merge_id": gid, "group_id": gid, "group": gid, "id": gid,
                "status": "merged", "state": "merged",
                "entries": [], "entry_ids": [], "entry_count": 0,
                "created_at": row["created_at"], "note": row["note"],
            })
        group = result[-1]
        if row["entry_id"] is not None:
            group["entries"].append(row["entry_id"])
    for group in result:
        group["entry_ids"] = list(group["entries"])
        group["entry_count"] = len(group["entries"])
    return {"merges": result, "groups": result, "count": len(result),
            "entry_count": len(member_of)}


def read_group(db, data):
    merge_id, _ = group_id(data, required=True)
    row = db.execute(
        "SELECT merge_id FROM grant_merge_groups WHERE merge_id=?", (merge_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"Unknown merge group: {merge_id}")
    result = group_result(db, merge_id)
    time = notices.now_value(data)
    result["as_of"] = time
    members = []
    for entry in result["entries"]:
        editions = notices.current(db, time, entry)
        current = editions[0] if editions else None
        members.append({
            "entry": entry, "grant": entry,
            "version": current["version"] if current else None,
            "state": current["state"] if current else "unpublished",
            "deadline": current.get("deadline") if current else None,
        })
    result["members"] = members
    return result


def plan_report(db, records, profile, seen, as_of, allow_new):
    """Use the merge overlay when present, otherwise the original planner."""
    member_of, groups = load_groups(db)
    if not member_of:
        return ranking.plan(records, profile, seen, as_of, allow_new=allow_new)
    return ranking.plan_with_groups(
        records, profile, seen, as_of, allow_new, member_of, groups,
    )


def _group_inbox_items(merge_id, delivered, live, profile, as_of):
    """Project one merged group's delivered entries onto the live inbox."""
    views = []
    for entry in delivered:
        record = live.get(entry["grant"])
        view = ranking.live_item(entry, record, profile, as_of)
        views.append((record, view))

    # Rule 1 of the withdrawal ladder: a delivered entry that is still
    # qualified stays the single live representation of the funding.
    qualified = [(record, view) for record, view in views
                 if record is not None and view is not None
                 and not profiles.eligibility(profile, record, as_of)]
    if qualified:
        qualified.sort(key=lambda pair: ranking.record_sort_key(pair[0], profile, as_of))
        _, view = qualified[0]
        view = dict(view)
        view["merge_id"] = merge_id
        view["merge_role"] = "continued"
        return [view]

    # No delivered-qualified entry: preserve the ordinary per-entry live
    # projections (withdrawal tombstones, pending corrections, current cards).
    return [view for _, view in views if view is not None]


def inbox_items(db, profile, as_of, delivered):
    """Merge-aware real-time inbox projection over actual delivered entries."""
    member_of, groups = load_groups(db)
    live = {row["grant"]: row for row in notices.current(db, as_of)}
    if not member_of:
        return [item for entry in delivered
                if (item := ranking.live_item(entry, live.get(entry["grant"]), profile, as_of))]

    items = []
    grouped = {}
    for entry in delivered:
        merge_id = member_of.get(entry["grant"])
        if merge_id is None:
            item = ranking.live_item(entry, live.get(entry["grant"]), profile, as_of)
            if item is not None:
                items.append(item)
        else:
            grouped.setdefault(merge_id, []).append(entry)

    for merge_id, entries in grouped.items():
        items.extend(_group_inbox_items(merge_id, entries, live, profile, as_of))

    return sorted(items, key=lambda item: item.get("grant", ""))


def merge_for_entry(db, entry_id):
    member_of, _ = load_groups(db)
    return member_of.get(entry_id)
