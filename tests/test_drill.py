import tempfile
import unittest
from pathlib import Path

from handback_drill.engine import Engine
from handback_drill.errors import DrillError
from handback_drill.planner import build_plan
from handback_drill.reading import ReadingRoom
from handback_drill.scenario import (
    run_branch,
    run_empty_walkthrough,
    run_old_plan,
    run_reading,
)
from handback_drill.store import Store


class DrillRulesTest(unittest.TestCase):
    def setUp(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        import os

        os.close(fd)
        os.unlink(path)
        self.db_path = path
        self.store = Store(path)
        self.engine = Engine(self.store)
        self.engine.reset("empty")

    def tearDown(self):
        self.store.close()
        for suffix in ("", "-wal", "-shm"):
            Path(self.db_path + suffix).unlink(missing_ok=True)

    def test_delivered_command_without_receipt_does_not_open_new_station(self):
        self.engine.deliver_switch("A")
        auth = self.engine.authority_snapshot()["authority"]["A"]
        self.assertEqual(auth["station"], "old-station")
        self.assertIn("without_receipt", auth["basis"])

        self.engine.create_order({"id": "O1", "cabinets": ["A"]})
        with self.assertRaises(DrillError) as ctx:
            self.engine.issue_order("O1", "new-station")
        self.assertEqual(ctx.exception.code, "station_not_authorized")

    def test_durable_deactivation_allows_new_station_success(self):
        self.engine.successful_switch("A")
        self.engine.create_order(
            {"id": "O1", "cabinets": ["A"], "delivery_site": "new-site"}
        )
        result = self.engine.issue_order("O1")
        self.assertEqual(result["voucher"]["status"], "completed")
        self.assertFalse(result["resigned"])

    def test_lease_expiry_transfers_without_receipt(self):
        self.engine.advance(to=4)
        auth = self.engine.authority_snapshot()["authority"]["B"]
        self.assertEqual(auth["station"], "new-station")
        self.assertEqual(auth["basis"], "trusted_lease_expiry")

    def test_joint_keeps_half_and_resumes_without_duplicate(self):
        self.engine.successful_switch("A")
        self.engine.successful_switch("B")
        self.engine.set_route("B", False, "new")
        self.engine.create_order({"id": "J1", "cabinets": ["A", "B"]})

        half = self.engine.issue_order("J1")
        self.assertEqual(half["voucher"]["status"], "partial")
        self.assertEqual(
            [a["cabinet"] for a in half["voucher"]["acceptances"]], ["A"]
        )
        self.assertTrue(self.engine.todos(True))

        self.engine.set_route("B", True, "new")
        done = self.engine.issue_order("J1")
        self.assertEqual(done["voucher"]["status"], "completed")
        self.assertEqual([a["cabinet"] for a in done["new_acceptances"]], ["B"])
        self.assertEqual(len(done["voucher"]["acceptances"]), 2)

        again = self.engine.issue_order("J1")
        self.assertTrue(again["already_completed"])
        self.assertFalse(again["resigned"])
        self.assertEqual(len(again["voucher"]["acceptances"]), 2)

    def test_restart_preserves_facts(self):
        self.engine.successful_switch("A")
        self.engine.create_order({"id": "O1", "cabinets": ["A"]})
        self.engine.issue_order("O1")

        review = self.engine.restart_review()
        order = next(o for o in review["orders"] if o["id"] == "O1")
        self.assertEqual(order["status"], "completed")
        replay = self.engine.issue_order("O1")
        self.assertTrue(replay["already_completed"])

    def test_explicit_future_station_can_keep_half_during_split(self):
        self.engine.successful_switch("A")
        self.engine.create_order({"id": "J1", "cabinets": ["A", "B"]})

        with self.assertRaises(DrillError) as ctx:
            self.engine.issue_order("J1")
        self.assertEqual(ctx.exception.code, "split_authority")

        half = self.engine.issue_order("J1", "new-station")
        self.assertEqual(half["voucher"]["status"], "partial")
        self.assertEqual([a["cabinet"] for a in half["voucher"]["acceptances"]], ["A"])
        self.assertEqual(self.engine.todos(True)[0]["kind"], "waiting_for_generation_boundary")

        self.engine.advance(to=4)
        done = self.engine.issue_order("J1")
        self.assertEqual(done["voucher"]["status"], "completed")
        self.assertEqual([a["cabinet"] for a in done["new_acceptances"]], ["B"])

    def test_actual_image_rewind_recovers_signed_voucher(self):
        self.engine.snapshot_image("last-night", "IMG0")
        self.engine.successful_switch("A")
        self.engine.create_order({"id": "O1", "cabinets": ["A"]})
        self.engine.issue_order("O1")

        # A last-night station image can genuinely rewind station tables, but
        # simulated cabinet receipts survive outside that image.
        self.engine.restore_image_claim({"snapshot_id": "IMG0"})
        self.assertIsNone(self.engine._voucher_for_order("O1"))
        self.engine.create_order({"id": "O1", "cabinets": ["A"]})

        recovered = self.engine.issue_order("O1")
        self.assertTrue(recovered["recovered_from_image"])
        self.assertTrue(recovered["already_completed"])
        self.assertFalse(recovered["resigned"])

    def test_planner_selects_early_a_for_hard_patience(self):
        branch = Engine(Store(":memory:"))
        branch.reset("branch")
        plan = build_plan(branch)
        self.assertEqual(plan["selected_boundary"], "early-per-cabinet")
        self.assertTrue(any(a.get("cabinet") == "A" for p in [plan["plans"]["early_per_cabinet"]] for a in p["actions"]))


class ScenarioReplayTest(unittest.TestCase):
    def test_empty_walkthrough_passes(self):
        path = tempfile.mktemp(suffix=".db")
        result = run_empty_walkthrough(path)
        self.assertTrue(result["ok"], result["checks"])

    def test_reconnect_and_offline_replays_pass(self):
        for case in ("reconnect", "offline"):
            path = tempfile.mktemp(suffix=".db")
            result = run_branch(case, path)
            self.assertTrue(result["ok"], result["checks"])

    def test_old_plan_passes(self):
        path = tempfile.mktemp(suffix=".db")
        result = run_old_plan(path)
        self.assertTrue(result["ok"], result["checks"])

    def test_reading_replay_passes(self):
        path = tempfile.mktemp(suffix=".db")
        result = run_reading(path)
        self.assertTrue(result["ok"], result["checks"])


class ReadingRoomTest(unittest.TestCase):
    def setUp(self):
        import os
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.unlink(path)
        self.db_path = path
        self.store = Store(path)
        self.engine = Engine(self.store)
        self.engine.reset("branch")
        self.room = ReadingRoom(self.engine)
        self.engine.successful_switch("A")
        self.engine.successful_switch("B")
        self.engine.set_route("B", True, "new")
        self.engine.advance(to=2)
        self.engine.issue_order("O-JOINT-AB")
        self.room.add_reader("R1", "甲")
        self.room.add_reader("R2", "乙")

    def tearDown(self):
        self.store.close()
        for suffix in ("", "-wal", "-shm"):
            Path(self.db_path + suffix).unlink(missing_ok=True)

    def _seal(self, allow=4, actual=None):
        return self.room.seal_record(
            record_id="CR1", title="原件", order_id="O-JOINT-AB",
            actual_acceptance=actual or {"A": 1, "B": 3},
            allow_beats=allow, clock_version="v1",
            permissions={"R1": ["D1", "D2"], "R2": ["D1"]},
            directories=["D1", "D2"], at=2,
        )

    def test_last_acceptance_is_completion(self):
        sealed = self._seal(actual={"A": 1, "B": 3})
        self.assertEqual(sealed["completion_tick"], 3)
        self.assertEqual(sealed["first_acceptance"], 1)
        self.assertEqual(sealed["reading_deadline"], 7)

    def test_short_slip_window_is_frozen(self):
        self._seal()
        ro = self.room.create_reading_order(
            reader_id="R1", cold_record_id="CR1", scope=["D1"], at=4
        )
        slip = self.room.sign_short_slip(ro["id"], at=4)
        self.assertEqual((slip["valid_from_tick"], slip["valid_through_tick"]), (4, 7))
        # Erratum later does not widen the existing slip.
        self.room.publish_errata(
            errata_id="E1", cold_record_id="CR1", cabinet="B",
            corrected_tick=2, clock_version="v2", at=4,
        )
        self.assertEqual(self.room._slip(slip["id"])["valid_through_tick"], 7)

    def test_offline_service_uses_sealed_index(self):
        self._seal()
        ro = self.room.create_reading_order(
            reader_id="R1", cold_record_id="CR1", scope=["D1"], at=4
        )
        slip = self.room.sign_short_slip(ro["id"], at=4)
        out = self.room.serve_directory(slip["id"], "D1", at=4, offline=True)
        self.assertTrue(out["ok"])
        self.assertEqual(out["reading_receipt"]["served_offline"], 1)

    def test_errata_reopen_signs_new_version(self):
        self._seal()
        self.room.publish_errata(
            errata_id="E1", cold_record_id="CR1", cabinet="B",
            corrected_tick=2, clock_version="v2", at=4,
        )
        self.assertEqual(self.room.latest_sealed_index("CR1")["version"], 1)
        ro = self.room.create_reading_order(
            reader_id="R2", cold_record_id="CR1", scope=["D1"], at=5
        )
        result = self.room.reopen(ro["id"], at=5, timeliness_online=True)
        self.assertTrue(result["viewable"])
        self.assertEqual(self.room.latest_sealed_index("CR1")["version"], 2)
        self.assertEqual(self.room.list_sealed_indexes("CR1")[0]["errata_applied"], [])

    def test_expired_window_signs_no_new_slip(self):
        self._seal(allow=4, actual={"A": 1, "B": 1})  # completion 1, deadline 5
        ro = self.room.create_reading_order(
            reader_id="R2", cold_record_id="CR1", scope=["D1"], at=6
        )
        result = self.room.reopen(ro["id"], at=6, timeliness_online=True)
        self.assertFalse(result["viewable"])
        self.assertEqual(result["reason"], "reading_window_expired")

    def test_revoked_reader_denied_while_others_open(self):
        self._seal()
        ro = self.room.create_reading_order(
            reader_id="R1", cold_record_id="CR1", scope=["D1", "D2"], at=4
        )
        slip = self.room.sign_short_slip(ro["id"], at=4)
        self.room.serve_directory(slip["id"], "D1", at=4)
        self.room.revoke("R1", "CR1", at=5)
        with self.assertRaises(DrillError) as ctx:
            self.room.serve_directory(slip["id"], "D2", at=6)
        self.assertEqual(ctx.exception.code, "reading_right_revoked")
        self.assertTrue(self.room.cold_record("CR1")["cold_accessible"])

    def test_one_trip_returns_one_directory(self):
        self._seal()
        ro1 = self.room.create_reading_order(
            reader_id="R1", cold_record_id="CR1", scope=["D1", "D2"], at=4
        )
        slip1 = self.room.sign_short_slip(ro1["id"], at=4)
        batch = self.room.serve_batch(
            [{"short_slip_id": slip1["id"], "directory": "D1"},
             {"short_slip_id": slip1["id"], "directory": "D2"}],
            at=4, trips=1,
        )
        self.assertEqual(len(batch["served"]), 1)
        self.assertEqual(batch["owed"][0]["reason"], "trip_budget_exhausted")
        self.assertEqual(self.room.owed_directories(slip1["id"]), ["D2"])

    def test_audit_reports_read_and_owed(self):
        self._seal()
        ro = self.room.create_reading_order(
            reader_id="R1", cold_record_id="CR1", scope=["D1", "D2"], at=4
        )
        slip = self.room.sign_short_slip(ro["id"], at=4)
        self.room.serve_directory(slip["id"], "D1", at=4, offline=True)
        audit = self.room.reading_audit()
        r1 = next(r for r in audit["readers"] if r["reader_id"] == "R1")
        self.assertEqual({x["directory"] for x in r1["read"]}, {"D1"})
        self.assertTrue(any("D2" in o["owed_directories"] for o in r1["owed"]))


if __name__ == "__main__":
    unittest.main()
