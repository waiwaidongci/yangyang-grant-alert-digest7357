"""Tests for duplicate entry merges, withdrawal fallback and split restoration."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError
from service.http_api import ApiServer
from service.scenario import load_steps, play
from tests._grant import GrantCase

T0 = "2026-12-01T08:00:00Z"
T1 = "2026-12-01T12:00:00Z"
T2 = "2026-12-02T08:00:00Z"
T3 = "2026-12-03T08:00:00Z"
T4 = "2026-12-04T08:00:00Z"
NEAR = "2026-12-08T08:00:00Z"
FAR = "2026-12-20T08:00:00Z"

MERGE_PROFILE = {
    "subscriber": "merge-coop", "version": 1, "regions": ["north-district"],
    "applicants": ["cooperative"], "topics": ["workshops", "accessibility"],
    "priority_topics": ["workshops"], "muted_topics": [], "max_items": 5,
}
SMALL_PROFILE = {**MERGE_PROFILE, "max_items": 1}


def entry(eid, *, region="north-district", topics=("workshops",), deadline=FAR,
          amount=2000, version=1, effective=T0, title=None, publisher="civic-fund",
          state="active", reason="Funding round cancelled."):
    if state == "withdrawn":
        return {"grant": eid, "version": version, "publisher": publisher,
                "effective": effective, "reason": reason}
    return {"grant": eid, "version": version, "publisher": publisher, "effective": effective,
            "title": title or f"Entry {eid}", "description": f"Simulated notice for {eid}.",
            "region": region, "deadline": deadline, "max_amount": amount,
            "topics": list(topics), "applicants": ["cooperative"]}


# Score table at T1 (see ranking.score):
#   entry-a north/workshops/FAR        -> 16 points, qualified
#   entry-b south/workshops+access/NEAR -> 20 points but region-ineligible
#   entry-c north/workshops+access/NEAR -> 24 points, qualified (winner)


class MergeManagementTests(GrantCase):
    def test_merge_groups_entries_and_supports_queries_and_aliases(self):
        self.call("save_subscription", **MERGE_PROFILE)
        self.call("publish_grant", **entry("entry-e1"))
        self.call("publish_grant", **entry("entry-e2"))
        self.call("publish_grant", **entry("entry-e3"))
        self.call("publish_grant", **entry("entry-e4"))

        result = self.call("merge_grant_entries", entries=["entry-e2", "entry-e1"],
                           merge_id="dup-one")
        self.assertEqual(result["status"], "merged")
        self.assertEqual(result["entries"], ["entry-e1", "entry-e2"])
        self.assertEqual(result["entry_count"], 2)
        self.assertFalse(result["already"])

        listed = self.call("list_grant_merges")
        self.assertEqual([g["merge_id"] for g in listed["merges"]], ["dup-one"])
        self.assertEqual(listed["count"], 1)

        detail = self.call("read_grant_merge", merge_id="dup-one", as_of=T1)
        self.assertEqual([m["entry"] for m in detail["members"]], ["entry-e1", "entry-e2"])
        self.assertTrue(all(m["state"] == "active" and m["version"] == 1 for m in detail["members"]))

        # Retrying the same confirmation through an alias is idempotent.
        retry = self.call("merge_entries", entries=["entry-e1", "entry-e2"], merge_id="dup-one")
        self.assertTrue(retry["already"])
        self.assertEqual(self.call("list_grant_merges")["count"], 1)

        # Alias action names and alternate group field spellings work.
        self.call("merge_announcements", group="alias-g2",
                  entries=["entry-e3", "entry-e4"])
        self.assertEqual(self.call("list_grant_merges")["count"], 2)
        split_alias = self.call("unmerge_grant_entries", merge="alias-g2")
        self.assertTrue(split_alias["split"])
        self.assertEqual(self.call("list_grant_merges")["count"], 1)
        self.assertEqual([g["merge_id"] for g in self.call("list_grant_merges")["merges"]],
                         ["dup-one"])

    def test_split_removes_group_and_alias_identification(self):
        self.call("save_subscription", **MERGE_PROFILE)
        self.call("publish_grant", **entry("entry-e1"))
        self.call("publish_grant", **entry("entry-e2"))
        merged = self.call("merge_grant_entries", entries=["entry-e1", "entry-e2"])
        gid = merged["merge_id"]
        self.assertTrue(gid.startswith("merge-"))

        # Split may identify the group by its member entries alone.
        split = self.call("split_grant_merge", entries=["entry-e1", "entry-e2"])
        self.assertTrue(split["split"])
        self.assertEqual(split["entries"], ["entry-e1", "entry-e2"])
        self.assertEqual(self.call("list_grant_merges")["count"], 0)
        with self.assertRaisesRegex(ValueError, "Unknown merge group"):
            self.call("read_grant_merge", merge_id=gid)
        with self.assertRaisesRegex(ValueError, "Unknown merge group"):
            self.call("split_grant_merge", merge_id=gid)

    def test_merge_validation(self):
        self.call("save_subscription", **MERGE_PROFILE)
        self.call("publish_grant", **entry("entry-e1"))
        self.call("publish_grant", **entry("entry-e2"))
        with self.assertRaisesRegex(ValueError, "at least two"):
            self.call("merge_grant_entries", entries=["entry-e1"])
        with self.assertRaisesRegex(ValueError, "cannot repeat"):
            self.call("merge_grant_entries", entries=["entry-e1", "entry-e1"])
        with self.assertRaisesRegex(ValueError, "Unknown announcement entry"):
            self.call("merge_grant_entries", entries=["entry-e1", "ghost-entry"])
        self.call("merge_grant_entries", merge_id="g1", entries=["entry-e1", "entry-e2"])
        self.call("publish_grant", **entry("entry-e3"))
        with self.assertRaisesRegex(ValueError, "already belongs to merge g1"):
            self.call("merge_grant_entries", merge_id="g2", entries=["entry-e2", "entry-e3"])
        with self.assertRaisesRegex(ValueError, "different set"):
            self.call("merge_grant_entries", merge_id="g1", entries=["entry-e1", "entry-e3"])
        # Failed merges roll back completely.
        self.assertEqual(self.call("list_grant_merges")["count"], 1)

    def test_read_grant_exposes_merge_membership(self):
        self.call("save_subscription", **MERGE_PROFILE)
        self.call("publish_grant", **entry("entry-a"))
        self.call("publish_grant", **entry("entry-c", topics=("workshops", "accessibility"), deadline=NEAR))
        self.call("merge_grant_entries", merge_id="fund", entries=["entry-a", "entry-c"])
        viewed = self.call("read_grant", grant="entry-c", as_of=T1)
        self.assertEqual(viewed["merge_id"], "fund")
        self.assertEqual(viewed["merge_entries"], ["entry-a", "entry-c"])
        open_list = self.call("available_grants", as_of=T1)["notices"]
        annotated = {row["grant"]: row.get("merge_id") for row in open_list}
        self.assertEqual(annotated["entry-a"], "fund")
        self.assertEqual(annotated["entry-c"], "fund")


class MergePlanningTests(GrantCase):
    def setUp(self):
        super().setUp()
        self.call("save_subscription", **MERGE_PROFILE)
        self.call("publish_grant", **entry("entry-a"))
        self.call("publish_grant", **entry("entry-b", region="south-district",
                                           topics=("workshops", "accessibility"), deadline=NEAR, amount=5000))
        self.call("publish_grant", **entry("entry-c", topics=("workshops", "accessibility"), deadline=NEAR))

    def test_merged_group_recommends_only_top_qualified_entry(self):
        self.call("merge_grant_entries", merge_id="fund", entries=["entry-a", "entry-b", "entry-c"])
        report = self.call("preview_digest", subscriber="merge-coop", as_of=T1)
        self.assertEqual([item["grant"] for item in report["items"]], ["entry-c"])
        winner = report["items"][0]
        self.assertEqual(winner["kind"], "new")
        self.assertEqual(winner["ranking"]["points"], 24)
        self.assertEqual(winner["merge_id"], "fund")
        self.assertEqual(winner["merge_role"], "recommended")
        self.assertEqual(winner["merge"]["entries"], ["entry-a", "entry-b", "entry-c"])
        self.assertEqual(report["eligible_new"], 1)
        self.assertEqual(report["not_selected"], 0)
        self.assertEqual(report["excluded"]["region"], 1)  # high-scoring entry-b is ineligible
        self.assertEqual(report["excluded"]["merged-duplicate"], 1)  # qualified entry-a suppressed
        decision = report["merge_decisions"][0]
        self.assertEqual(decision["outcome"], "recommend")
        self.assertEqual(decision["entry"], "entry-c")

    def test_without_merge_all_three_entries_plan_independently(self):
        report = self.call("preview_digest", subscriber="merge-coop", as_of=T1)
        # entry-b fails the region filter; a and c are fresh, c ranks first.
        self.assertEqual([item["grant"] for item in report["items"]], ["entry-c", "entry-a"])
        self.assertEqual(report["eligible_new"], 2)
        self.assertEqual(report["excluded"]["region"], 1)
        self.assertNotIn("merge_decisions", report)


class MergeDedupOverlayTests(GrantCase):
    def test_any_delivered_entry_blocks_new_recommendation_for_group(self):
        self.call("save_subscription", **SMALL_PROFILE)
        # Only only-a exists when the first digest goes out, so it is received.
        self.call("publish_grant", **entry("only-a", title="Only A"))
        self.call("deliver_digest", subscriber="merge-coop", digest="da", as_of=T1)
        # A stronger duplicate entry appears afterwards and is merged in.
        self.call("publish_grant", **entry("late-c", topics=("workshops", "accessibility"), deadline=NEAR))
        self.call("merge_grant_entries", merge_id="fund-late", entries=["only-a", "late-c"])
        report = self.call("preview_digest", subscriber="merge-coop", as_of=T2)
        self.assertEqual(report["items"], [])
        self.assertEqual(report["eligible_new"], 0)
        self.assertEqual(report["merge_decisions"][0]["outcome"], "held")
        # A real digest in the new slot sends nothing new for the group.
        delivered = self.call("deliver_digest", subscriber="merge-coop", digest="after-merge", as_of=T2)
        self.assertEqual(delivered["items"], [])
        self.assertEqual([row["grant"] for row in self.call("delivered_grants", subscriber="merge-coop")["items"]],
                         ["only-a"])

    def test_merge_then_split_restores_actual_entry_dedup(self):
        self.call("save_subscription", **MERGE_PROFILE)
        self.call("publish_grant", **entry("entry-a"))
        self.call("publish_grant", **entry("entry-c", topics=("workshops", "accessibility"), deadline=NEAR))
        self.call("merge_grant_entries", merge_id="tmp", entries=["entry-a", "entry-c"])
        sent = self.call("deliver_digest", subscriber="merge-coop", digest="m1", as_of=T1)
        self.assertEqual([i["grant"] for i in sent["items"]], ["entry-c"])
        self.call("split_grant_merge", merge_id="tmp")
        preview = self.call("preview_digest", subscriber="merge-coop", as_of=T2)
        self.assertEqual([i["grant"] for i in preview["items"]], ["entry-a"])
        self.call("deliver_digest", subscriber="merge-coop", digest="m2", as_of=T2)
        grants = {row["grant"]: row["delivered_by"]
                  for row in self.call("delivered_grants", subscriber="merge-coop")["items"]}
        self.assertEqual(grants, {"entry-a": "m2", "entry-c": "m1"})


class MergeWithdrawalLadderTests(GrantCase):
    def test_continue_with_already_received_qualified_entry_sends_nothing(self):
        self.call("save_subscription", **SMALL_PROFILE)
        self.call("publish_grant", **entry("entry-a"))
        self.call("deliver_digest", subscriber="merge-coop", digest="da", as_of=T1)
        self.call("publish_grant", **entry("entry-c", topics=("workshops", "accessibility"), deadline=NEAR))
        self.call("deliver_digest", subscriber="merge-coop", digest="dc", as_of=T2)
        self.call("merge_grant_entries", merge_id="shared-fund", entries=["entry-a", "entry-c"])
        self.call("withdraw_grant", **entry("entry-a", version=2, effective=T3, state="withdrawn"))

        result = self.call("deliver_digest", subscriber="merge-coop", digest="d3", as_of=T3)
        self.assertEqual(result["items"], [])
        self.assertEqual(result["withdrawals"], 0)
        self.assertEqual(result["corrections"], 0)
        decision = result["merge_decisions"][0]
        self.assertEqual(decision["outcome"], "continue-delivered")
        self.assertEqual(decision["entry"], "entry-c")

        inbox = self.call("current_inbox", subscriber="merge-coop", as_of=T3)
        self.assertEqual([item["grant"] for item in inbox["items"]], ["entry-c"])
        self.assertEqual(inbox["items"][0]["merge_role"], "continued")
        self.assertNotIn("Entry entry-a", json.dumps(inbox, ensure_ascii=False))

        delivered = {row["grant"]: row for row in
                     self.call("delivered_grants", subscriber="merge-coop")["items"]}
        self.assertEqual((delivered["entry-a"]["version"], delivered["entry-a"]["kind"]), (1, "new"))
        self.assertEqual(delivered["entry-a"]["delivered_by"], "da")
        self.assertEqual(delivered["entry-c"]["delivered_by"], "dc")

    def test_withdrawn_received_entry_reissues_top_qualified_entry(self):
        self.call("save_subscription", **SMALL_PROFILE)
        self.call("publish_grant", **entry("entry-a"))
        self.call("deliver_digest", subscriber="merge-coop", digest="da", as_of=T1)
        self.call("publish_grant", **entry("entry-c", topics=("workshops", "accessibility"), deadline=NEAR))
        self.call("merge_grant_entries", merge_id="reissue-fund", entries=["entry-a", "entry-c"])
        self.call("withdraw_grant", **entry("entry-a", version=2, effective=T3, state="withdrawn"))

        result = self.call("deliver_digest", subscriber="merge-coop", digest="dr", as_of=T3)
        self.assertEqual(len(result["items"]), 1)
        replacement = result["items"][0]
        self.assertEqual(replacement["grant"], "entry-c")
        self.assertEqual(replacement["kind"], "new")
        self.assertEqual(replacement["merge_role"], "replacement")
        self.assertEqual(replacement["replacement_for"], ["entry-a"])
        self.assertEqual(result["withdrawals"], 0)
        self.assertEqual(result["merge_decisions"][0]["outcome"], "reissue")

        delivered = {row["grant"]: row for row in
                     self.call("delivered_grants", subscriber="merge-coop")["items"]}
        self.assertEqual(delivered["entry-c"]["delivered_by"], "dr")
        self.assertEqual(delivered["entry-a"]["delivered_by"], "da")
        self.assertEqual(delivered["entry-a"]["kind"], "new")

        inbox = self.call("current_inbox", subscriber="merge-coop", as_of=T3)
        self.assertEqual([item["grant"] for item in inbox["items"]], ["entry-c"])
        ledger = self.call("subscription_ledger", subscriber="merge-coop")
        self.assertEqual(ledger["receipts"], 2)
        self.assertEqual(ledger["delivered"], {"new": 2, "corrections": 0, "withdrawals": 0})

    def test_no_available_entry_sends_the_withdrawal(self):
        self.call("save_subscription", **MERGE_PROFILE)
        self.call("publish_grant", **entry("entry-a"))
        self.call("publish_grant", **entry("entry-c", topics=("workshops", "accessibility"), deadline=NEAR))
        self.call("merge_grant_entries", merge_id="dead-fund", entries=["entry-a", "entry-c"])
        first = self.call("deliver_digest", subscriber="merge-coop", digest="dm", as_of=T1)
        self.assertEqual([i["grant"] for i in first["items"]], ["entry-c"])

        # Every entry of the merged funding is withdrawn before the next list.
        self.call("withdraw_grant", **entry("entry-c", version=2, effective=T3, state="withdrawn"))
        self.call("withdraw_grant", **entry("entry-a", version=2, effective=T3, state="withdrawn"))
        result = self.call("deliver_digest", subscriber="merge-coop", digest="dw", as_of=T3)
        self.assertEqual([(i["grant"], i["kind"], i["version"]) for i in result["items"]],
                         [("entry-c", "withdrawal", 2)])
        self.assertEqual(result["withdrawals"], 1)
        self.assertEqual(result["merge_decisions"][0]["outcome"], "withdraw")

        inbox = self.call("current_inbox", subscriber="merge-coop", as_of=T3)
        self.assertEqual([(i["grant"], i["kind"]) for i in inbox["items"]],
                         [("entry-c", "withdrawal")])

    def test_split_restores_per_entry_dedup_and_old_receipts_still_read(self):
        self.call("save_subscription", **MERGE_PROFILE)
        self.call("publish_grant", **entry("entry-a"))
        self.call("publish_grant", **entry("entry-c", topics=("workshops", "accessibility"), deadline=NEAR))
        self.call("merge_grant_entries", merge_id="tmp-fund", entries=["entry-a", "entry-c"])
        merged = self.call("deliver_digest", subscriber="merge-coop", digest="merged-digest", as_of=T1)
        self.assertEqual([i["grant"] for i in merged["items"]], ["entry-c"])

        self.call("split_grant_merge", merge_id="tmp-fund")
        # The never-delivered entry-a is a fresh opportunity again; entry-c is
        # recognized from the actual delivered receipt.
        preview = self.call("preview_digest", subscriber="merge-coop", as_of=T2)
        self.assertEqual([i["grant"] for i in preview["items"]], ["entry-a"])
        self.call("deliver_digest", subscriber="merge-coop", digest="after-split", as_of=T2)

        # Old receipt bodies are immutable and still queryable exactly as stored.
        old = self.call("digest_receipt", subscriber="merge-coop", digest="merged-digest")
        self.assertEqual(len(old["items"]), 1)
        self.assertEqual((old["items"][0]["grant"], old["items"][0]["version"], old["items"][0]["kind"]),
                         ("entry-c", 1, "new"))
        audit = self.call("audit_digest_sources", subscriber="merge-coop",
                          digest="merged-digest", as_of=T2)
        self.assertEqual(audit["items"][0], {
            "grant": "entry-c", "delivered_version": 1, "current_version": 1, "state": "current",
        })

        # Withdrawing entry-c afterwards updates audit views but never the receipt.
        self.call("withdraw_grant", **entry("entry-c", version=2, effective=T3, state="withdrawn"))
        audit_later = self.call("audit_digest_sources", subscriber="merge-coop",
                                digest="merged-digest", as_of=T3)
        self.assertEqual(audit_later["items"][0]["state"], "withdrawn")
        self.assertEqual(audit_later["items"][0]["current_version"], 2)
        old_again = self.call("digest_receipt", subscriber="merge-coop", digest="merged-digest")
        self.assertEqual(old_again["items"][0]["version"], 1)

        delivered = {row["grant"]: row for row in
                     self.call("delivered_grants", subscriber="merge-coop")["items"]}
        self.assertEqual(delivered["entry-c"]["delivered_by"], "merged-digest")
        self.assertEqual(delivered["entry-a"]["delivered_by"], "after-split")


class MergeConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "merge.sqlite3"
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        self.app.dispatch("save_subscription", MERGE_PROFILE)
        self.app.dispatch("publish_grant", entry("entry-a"))
        self.app.dispatch("publish_grant", entry("entry-c", topics=("workshops", "accessibility"), deadline=NEAR))

    def call(self, name, **data):
        return self.app.dispatch(name, data)[0]

    def test_concurrent_identical_merges_commit_one_group(self):
        gate = Barrier(4)

        def merge_once(_):
            gate.wait(timeout=10)
            return self.call("merge_grant_entries", entries=["entry-a", "entry-c"])

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(merge_once, range(4)))
        self.assertEqual(len({r["merge_id"] for r in results}), 1)
        self.assertTrue(all(r["status"] == "merged" for r in results))
        self.assertEqual(self.call("list_grant_merges")["count"], 1)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM grant_merge_groups").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM grant_merge_entries").fetchone()[0], 2)

    def test_concurrent_same_digest_sends_winner_once(self):
        self.call("merge_grant_entries", merge_id="race-fund", entries=["entry-a", "entry-c"])
        gate = Barrier(3)

        def deliver_once(_):
            gate.wait(timeout=10)
            return self.call("deliver_digest", subscriber="merge-coop",
                             digest="same-batch", as_of=T1)

        with ThreadPoolExecutor(max_workers=3) as pool:
            reports = list(pool.map(deliver_once, range(3)))
        self.assertEqual(sum(not report["replayed"] for report in reports), 1)
        self.assertEqual(sum(report["replayed"] for report in reports), 2)
        self.assertEqual({tuple(item["grant"] for item in report["items"]) for report in reports},
                         {("entry-c",)})
        with self.app.storage.connection() as db:
            rows = db.execute(
                "SELECT grant_id FROM grant_delivered WHERE subscriber=? ORDER BY grant_id",
                ("merge-coop",),
            ).fetchall()
            self.assertEqual([row["grant_id"] for row in rows], ["entry-c"])
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM grant_digests WHERE digest=?", ("same-batch",)).fetchone()[0], 1,
            )

    def test_merge_split_and_digest_race_is_linearizable(self):
        gate = Barrier(4)
        errors = []

        def merge():
            gate.wait(timeout=10)
            try:
                self.call("merge_grant_entries", merge_id="race-group", entries=["entry-a", "entry-c"])
            except ServiceError as exc:
                errors.append(exc)

        def deliver():
            gate.wait(timeout=10)
            try:
                self.call("deliver_digest", subscriber="merge-coop", digest="race-digest", as_of=T1)
            except ServiceError as exc:
                errors.append(exc)

        def split():
            gate.wait(timeout=10)
            try:
                self.call("split_grant_merge", merge_id="race-group")
            except ServiceError as exc:
                errors.append(exc)

        def retry_merge():
            gate.wait(timeout=10)
            try:
                self.call("merge_grant_entries", merge_id="race-group", entries=["entry-a", "entry-c"])
            except ServiceError as exc:
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(fn) for fn in (merge, deliver, split, retry_merge)]
            for future in futures:
                future.result(timeout=30)
        self.assertTrue(all(exc.status in (409, 422) for exc in errors))

        receipt = self.call("digest_receipt", subscriber="merge-coop", digest="race-digest")
        grants = [item["grant"] for item in receipt["items"]]
        # Commit order decides whether the digest saw the overlay or not.
        self.assertIn(grants, (["entry-c"], ["entry-c", "entry-a"]))

        # A retry of the same list never sends again.
        retry = self.call("deliver_digest", subscriber="merge-coop", digest="race-digest", as_of=T1)
        self.assertTrue(retry["replayed"])


class MergeHttpContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        app = Application(Path(cls.directory.name) / "merge-http.sqlite3",
                          workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        app.dispatch("save_subscription", MERGE_PROFILE)
        app.dispatch("publish_grant", entry("entry-a"))
        app.dispatch("publish_grant", entry("entry-c", topics=("workshops", "accessibility"), deadline=NEAR))
        cls.api = ApiServer(("127.0.0.1", 0), app)
        cls.addClassCleanup(cls.api.server_close)
        worker = Thread(target=cls.api.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join, 2)
        cls.addClassCleanup(cls.api.shutdown)

    def request(self, method, path, body=None, headers=None):
        conn = HTTPConnection(*self.api.server_address, timeout=3)
        self.addCleanup(conn.close)
        payload = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, payload, headers or {})
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_merge_action_discovered_and_idempotent_over_http(self):
        status, actions = self.request("GET", "/v1/actions")
        self.assertEqual(status, 200)
        self.assertIn("merge_grant_entries", actions["actions"])
        self.assertIn("split_grant_merge", actions["actions"])

        headers = {"Content-Type": "application/json", "Idempotency-Key": "merge-http-key"}
        body = {"merge_id": "http-group", "entries": ["entry-a", "entry-c"]}
        first_status, first = self.request("POST", "/v1/actions/merge_grant_entries", body, headers)
        self.assertEqual(first_status, 200, first)
        self.assertFalse(first["replayed"])
        self.assertEqual(first["result"]["merge_id"], "http-group")

        second_status, second = self.request("POST", "/v1/actions/merge_grant_entries", body, headers)
        self.assertEqual(second_status, 200, second)
        self.assertTrue(second["replayed"])
        self.assertEqual(second["result"], first["result"])

        bad_status, bad = self.request("POST", "/v1/actions/merge_grant_entries",
                                       {"entries": ["entry-a"]},
                                       {"Content-Type": "application/json"})
        self.assertEqual(bad_status, 422)
        self.assertEqual(bad["error"]["code"], "invalid_action_input")


class MergeScenarioFixtureTests(unittest.TestCase):
    def test_merge_demo_fixture_plays_end_to_end(self):
        with TemporaryDirectory() as directory:
            app = Application(Path(directory) / "merge-demo.sqlite3",
                              workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
            steps = load_steps("fixtures/merge-demo.json")
            played = play(app, steps)
            self.assertEqual(played["passed"], len(steps))
            actions = [entry["action"] for entry in played["steps"]]
            self.assertIn("merge_grant_entries", actions)
            self.assertIn("split_grant_merge", actions)
            ledger = app.dispatch("subscription_ledger", {"subscriber": "merge-coop"})[0]
            self.assertEqual(ledger["receipts"], 3)
            self.assertEqual(ledger["delivered"], {"new": 2, "corrections": 0, "withdrawals": 1})


if __name__ == "__main__":
    unittest.main()
