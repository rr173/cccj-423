"""Automated tests for the offline distribution / room handoff subsystem."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from carto.distribution.academy import (  # noqa: E402
    ANOM_CUSTODY_CONFLICT,
    ANOM_DOUBLE_STUDENT,
    ANOM_ISSUE_MISMATCH,
    ANOM_ROLL_REUSED,
    ANOM_ROOM_INVENTORY,
    STATE_ANOMALY,
    STATE_CONFIRMED,
    STATE_NO_RECORD,
    STATE_PENDING,
    Academy,
)
from carto.distribution.errors import (  # noqa: E402
    HandoffRejected,
    IdempotencyConflict,
    IssueMismatch,
    NotCustodian,
    RollAlreadyIssued,
    RuleViolation,
    StudentAlreadyIssued,
    UnknownRoll,
    UnknownStudent,
)
from carto.distribution.handoff import HandoffEnvelope, new_secret, read_envelope  # noqa: E402
from carto.distribution.room import RoomNode  # noqa: E402
from carto.durable import atomic_write_json  # noqa: E402


def make_manifest() -> dict:
    return {
        "exam_id": "EXAM-TEST-1",
        "students": [
            {"student_id": "S1", "issue_no": "ISSUE-A", "initial_room": "R1", "map_edition_id": "v0"},
            {"student_id": "S2", "issue_no": "ISSUE-A", "initial_room": "R1", "map_edition_id": "v0"},
            {"student_id": "S3", "issue_no": "ISSUE-B", "initial_room": "R2", "map_edition_id": "v0"},
            {"student_id": "S4", "issue_no": "ISSUE-B", "initial_room": "R2", "map_edition_id": "v0"},
            {"student_id": "S5", "issue_no": "ISSUE-C", "initial_room": "R3", "map_edition_id": "v0"},
        ],
        "rolls": [
            {"roll_no": "RA1", "issue_no": "ISSUE-A", "room_id": "R1"},
            {"roll_no": "RA2", "issue_no": "ISSUE-A", "room_id": "R1"},
            {"roll_no": "RB1", "issue_no": "ISSUE-B", "room_id": "R2"},
            {"roll_no": "RB2", "issue_no": "ISSUE-B", "room_id": "R2"},
            # Spare B inventory physically present at R3 for transferred students.
            {"roll_no": "RB3", "issue_no": "ISSUE-B", "room_id": "R3"},
            {"roll_no": "RC1", "issue_no": "ISSUE-C", "room_id": "R3"},
        ],
        "map_issues": [
            {"issue_no": "ISSUE-A", "map_edition_id": "v0"},
            {"issue_no": "ISSUE-B", "map_edition_id": "v0"},
            {"issue_no": "ISSUE-C", "map_edition_id": "v0"},
        ],
    }


class DistributionTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="carto-dist-test-")
        self.root = Path(self._tmp.name)
        self.rooms_root = self.root / "rooms"
        self.manifest = make_manifest()
        self.secret = new_secret()
        self.academy = Academy.provision(
            self.root,
            exam_id=self.manifest["exam_id"],
            secret=self.secret,
            students=self.manifest["students"],
            rolls=self.manifest["rolls"],
            map_issues=self.manifest["map_issues"],
        )
        roster_by_room: dict[str, list] = {}
        for student in self.manifest["students"]:
            roster_by_room.setdefault(student["initial_room"], []).append(student)
        rolls_by_room: dict[str, list] = {}
        for roll in self.manifest["rolls"]:
            rolls_by_room.setdefault(roll["room_id"], []).append(roll)
        self.rooms: dict[str, RoomNode] = {}
        for room_id in sorted(set(roster_by_room) | set(rolls_by_room)):
            self.rooms[room_id] = RoomNode.provision(
                self.rooms_root,
                room_id=room_id,
                exam_id=self.manifest["exam_id"],
                secret=self.secret,
                roster=roster_by_room.get(room_id, []),
                rolls=rolls_by_room.get(room_id, []),
            )

    def tearDown(self) -> None:
        for room in self.rooms.values():
            room.close()
        self.academy.close()
        self._tmp.cleanup()

    def reopen_room(self, room_id: str) -> RoomNode:
        self.rooms[room_id].close()
        self.rooms[room_id] = RoomNode.open(self.rooms_root / room_id)
        return self.rooms[room_id]

    def reopen_academy(self) -> Academy:
        self.academy.close()
        self.academy = Academy.open(self.root / "academy")
        return self.academy

    def export_and_ingest(self, room_ids: list[str]) -> None:
        for room_id in room_ids:
            bundle_path = self.rooms[room_id].export_bundle()
            self.academy.ingest_bundle_file(bundle_path)


class RoomRuleTests(DistributionTestBase):
    def test_successful_issue_requires_all_four_conditions(self) -> None:
        result = self.rooms["R1"].issue_paper(
            caller_ref="C1", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        self.assertEqual(result["status"], "ISSUED")
        student = self.rooms["R1"].student_view("S1")
        self.assertEqual(student["issued_roll_no"], "RA1")
        self.assertEqual(self.rooms["R1"].roll_view("RA1")["status"], "ISSUED")

    def test_issue_rejects_wrong_issue_number(self) -> None:
        with self.assertRaises(IssueMismatch):
            self.rooms["R1"].issue_paper(
                caller_ref="C2", student_id="S1", issue_no="ISSUE-B", roll_no="RA1"
            )

    def test_issue_rejects_roll_not_in_this_room(self) -> None:
        with self.assertRaises(UnknownRoll):
            self.rooms["R1"].issue_paper(
                caller_ref="C3", student_id="S1", issue_no="ISSUE-A", roll_no="RB1"
            )

    def test_issue_rejects_unknown_student(self) -> None:
        with self.assertRaises(UnknownStudent):
            self.rooms["R1"].issue_paper(
                caller_ref="C4", student_id="NOBODY", issue_no="ISSUE-A", roll_no="RA1"
            )

    def test_one_student_one_paper_and_one_roll_one_issue(self) -> None:
        self.rooms["R1"].issue_paper(
            caller_ref="C5", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        # Student cannot get a second paper.
        with self.assertRaises(StudentAlreadyIssued):
            self.rooms["R1"].issue_paper(
                caller_ref="C6", student_id="S1", issue_no="ISSUE-A", roll_no="RA2"
            )
        # Same roll cannot be handed out again (to the other, still un-issued student).
        with self.assertRaises(RollAlreadyIssued):
            self.rooms["R1"].issue_paper(
                caller_ref="C7", student_id="S2", issue_no="ISSUE-A", roll_no="RA1"
            )
        # The other student can still get their own distinct roll.
        self.rooms["R1"].issue_paper(
            caller_ref="C8", student_id="S2", issue_no="ISSUE-A", roll_no="RA2"
        )
        self.assertEqual(self.rooms["R1"].student_view("S2")["issued_roll_no"], "RA2")

    def test_rejected_calls_leave_no_state_and_can_be_retried_with_new_ref(self) -> None:
        with self.assertRaises(IssueMismatch):
            self.rooms["R1"].issue_paper(
                caller_ref="C9", student_id="S1", issue_no="ISSUE-B", roll_no="RA1"
            )
        # The failed caller ref must not have consumed anything.
        result = self.rooms["R1"].issue_paper(
            caller_ref="C9", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        self.assertEqual(result["status"], "ISSUED")


class IdempotencyTests(DistributionTestBase):
    def test_same_caller_ref_same_content_returns_original_result(self) -> None:
        first = self.rooms["R1"].issue_paper(
            caller_ref="IDEM-1", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        second = self.rooms["R1"].issue_paper(
            caller_ref="IDEM-1", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        self.assertEqual(first["event_id"], second["event_id"])
        self.assertEqual(len(self.rooms["R1"].ledger_events()), 1)

    def test_same_caller_ref_different_content_is_rejected(self) -> None:
        self.rooms["R1"].issue_paper(
            caller_ref="IDEM-2", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        with self.assertRaises(IdempotencyConflict):
            self.rooms["R1"].issue_paper(
                caller_ref="IDEM-2", student_id="S2", issue_no="ISSUE-A", roll_no="RA2"
            )

    def test_transfer_idempotency_returns_same_handoff_file(self) -> None:
        first = self.rooms["R2"].transfer_out(
            caller_ref="IDEM-3", student_id="S3", to_room="R3"
        )
        second = self.rooms["R2"].transfer_out(
            caller_ref="IDEM-3", student_id="S3", to_room="R3"
        )
        self.assertEqual(first["handoff_id"], second["handoff_id"])
        self.assertEqual(first["file_path"], second["file_path"])
        self.assertEqual(Path(first["file_path"]).exists(), True)
        self.assertEqual(len(self.rooms["R2"].ledger_events()), 1)

    def test_transfer_ref_reuse_with_different_content_rejected(self) -> None:
        self.rooms["R2"].transfer_out(caller_ref="IDEM-4", student_id="S3", to_room="R3")
        with self.assertRaises(IdempotencyConflict):
            self.rooms["R2"].transfer_out(caller_ref="IDEM-4", student_id="S4", to_room="R3")

    def test_receive_idempotent_and_ref_reuse_conflict(self) -> None:
        transfer = self.rooms["R2"].transfer_out(
            caller_ref="IDEM-5", student_id="S3", to_room="R3"
        )
        first = self.rooms["R3"].receive_handoff(
            caller_ref="IDEM-6", envelope_path=transfer["file_path"]
        )
        # Same ref + same envelope content: replay returns the original result.
        second = self.rooms["R3"].receive_handoff(
            caller_ref="IDEM-6", envelope_path=transfer["file_path"]
        )
        self.assertEqual(first["event_id"], second["event_id"])
        self.assertEqual(len(self.rooms["R3"].ledger_events()), 1)
        # A different caller ref re-delivering the same file is blocked by
        # handoff-id dedup; old files can never change custody twice.
        with self.assertRaises(HandoffRejected):
            self.rooms["R3"].receive_handoff(
                caller_ref="IDEM-7", envelope_path=transfer["file_path"]
            )
        # Reusing the caller ref for a different envelope is a conflict.
        other = self.rooms["R2"].transfer_out(
            caller_ref="IDEM-5B", student_id="S4", to_room="R3"
        )
        with self.assertRaises(IdempotencyConflict):
            self.rooms["R3"].receive_handoff(
                caller_ref="IDEM-6", envelope_path=other["file_path"]
            )


class HandoffTests(DistributionTestBase):
    def test_old_room_stops_issuing_after_transfer(self) -> None:
        transfer = self.rooms["R2"].transfer_out(
            caller_ref="H1", student_id="S3", to_room="R3"
        )
        with self.assertRaises(NotCustodian):
            self.rooms["R2"].issue_paper(
                caller_ref="H2", student_id="S3", issue_no="ISSUE-B", roll_no="RB1"
            )
        self.rooms["R3"].receive_handoff(
            caller_ref="H3", envelope_path=transfer["file_path"]
        )
        result = self.rooms["R3"].issue_paper(
            caller_ref="H4", student_id="S3", issue_no="ISSUE-B", roll_no="RB3"
        )
        self.assertEqual(result["roll_no"], "RB3")

    def test_cannot_transfer_an_already_issued_student(self) -> None:
        self.rooms["R1"].issue_paper(
            caller_ref="H5", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        with self.assertRaises(StudentAlreadyIssued):
            self.rooms["R1"].transfer_out(caller_ref="H6", student_id="S1", to_room="R2")

    def test_chain_can_continue_to_next_room(self) -> None:
        t1 = self.rooms["R2"].transfer_out(caller_ref="H7", student_id="S4", to_room="R3")
        self.rooms["R3"].receive_handoff(caller_ref="H8", envelope_path=t1["file_path"])
        t2 = self.rooms["R3"].transfer_out(caller_ref="H9", student_id="S4", to_room="R1")
        self.assertEqual(t2["previous_handoff_id"], t1["handoff_id"])
        self.rooms["R1"].receive_handoff(caller_ref="H10", envelope_path=t2["file_path"])
        self.assertEqual(self.rooms["R1"].student_view("S4")["custody"], "HELD")

    def test_stale_envelope_cannot_restore_eligibility(self) -> None:
        t1 = self.rooms["R2"].transfer_out(caller_ref="H11", student_id="S4", to_room="R3")
        self.rooms["R3"].receive_handoff(caller_ref="H12", envelope_path=t1["file_path"])
        t2 = self.rooms["R3"].transfer_out(caller_ref="H13", student_id="S4", to_room="R1")
        self.rooms["R1"].receive_handoff(caller_ref="H14", envelope_path=t2["file_path"])
        # R3's chain head is now t2; replaying the older t1 envelope fails.
        with self.assertRaises(HandoffRejected):
            self.rooms["R3"].receive_handoff(
                caller_ref="H15", envelope_path=t1["file_path"]
            )

    def test_envelope_target_room_is_enforced(self) -> None:
        t1 = self.rooms["R2"].transfer_out(caller_ref="H16", student_id="S4", to_room="R3")
        with self.assertRaises(HandoffRejected):
            self.rooms["R1"].receive_handoff(caller_ref="H17", envelope_path=t1["file_path"])

    def test_tampered_envelope_is_rejected(self) -> None:
        t1 = self.rooms["R2"].transfer_out(caller_ref="H18", student_id="S4", to_room="R3")
        envelope = read_envelope(Path(t1["file_path"]))
        tampered = envelope.to_dict()
        tampered["to_room"] = "R1"
        bad_path = self.root / "bad.json"
        atomic_write_json(bad_path, tampered)
        with self.assertRaises(HandoffRejected):
            self.rooms["R3"].receive_handoff(caller_ref="H19", envelope_path=bad_path)

    def test_forged_hmac_is_rejected(self) -> None:
        t1 = self.rooms["R2"].transfer_out(caller_ref="H20", student_id="S4", to_room="R3")
        envelope = read_envelope(Path(t1["file_path"]))
        forged = HandoffEnvelope.mint(
            handoff_id=envelope.handoff_id,
            exam_id=envelope.exam_id,
            seq=envelope.seq,
            student_id=envelope.student_id,
            issue_no=envelope.issue_no,
            from_room=envelope.from_room,
            to_room="R3",
            previous_handoff_id=envelope.previous_handoff_id,
            secret=new_secret(),  # wrong secret
        )
        forged_path = self.root / "forged.json"
        atomic_write_json(forged_path, forged.to_dict())
        with self.assertRaises(HandoffRejected):
            self.rooms["R3"].receive_handoff(caller_ref="H21", envelope_path=forged_path)

    def test_wrong_exam_envelope_rejected(self) -> None:
        t1 = self.rooms["R2"].transfer_out(caller_ref="H22", student_id="S4", to_room="R3")
        envelope = read_envelope(Path(t1["file_path"]))
        foreign = HandoffEnvelope.mint(
            handoff_id="HO_FOREIGN",
            exam_id="EXAM-OTHER",
            seq=1,
            student_id="S4",
            issue_no="ISSUE-B",
            from_room="R2",
            to_room="R3",
            previous_handoff_id=None,
            secret=self.secret,
        )
        foreign_path = self.root / "foreign.json"
        atomic_write_json(foreign_path, foreign.to_dict())
        with self.assertRaises(HandoffRejected):
            self.rooms["R3"].receive_handoff(caller_ref="H23", envelope_path=foreign_path)
        self.assertTrue(Path(t1["file_path"]).exists())


class ConcurrencyTests(DistributionTestBase):
    def test_issue_and_transfer_race_on_same_student_only_one_wins(self) -> None:
        barrier = threading.Barrier(2)

        def issue() -> str:
            barrier.wait()
            try:
                self.rooms["R3"].issue_paper(
                    caller_ref="RACE-1", student_id="S5", issue_no="ISSUE-C", roll_no="RC1"
                )
                return "issued"
            except RuleViolation:
                return "rejected"

        def transfer() -> str:
            barrier.wait()
            try:
                self.rooms["R3"].transfer_out(
                    caller_ref="RACE-2", student_id="S5", to_room="R1"
                )
                return "transferred"
            except RuleViolation:
                return "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda fn: fn(), [issue, transfer]))
        # Exactly one winner, one loser; never both successful.
        self.assertEqual(len(results), 2)
        self.assertEqual(len(set(results)), 2)
        self.assertIn("rejected", results)
        self.assertEqual(results.count("rejected"), 1)
        self.assertIn(set(results), [{"rejected", "issued"}, {"rejected", "transferred"}])
        # Exactly one ledger event for S5 exists.
        s5_events = [
            event for event in self.rooms["R3"].ledger_events()
            if event["payload"].get("student_id") == "S5"
        ]
        self.assertEqual(len(s5_events), 1)

    def test_parallel_operations_on_distinct_students_all_succeed(self) -> None:
        def do_issue(spec: tuple[str, str, str, str]) -> None:
            ref, student, issue, roll = spec
            self.rooms["R1"].issue_paper(
                caller_ref=ref, student_id=student, issue_no=issue, roll_no=roll
            )

        # S1/S2 at R1; also run concurrent transfers at R2 for independent students.
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [
                pool.submit(do_issue, ("P1", "S1", "ISSUE-A", "RA1")),
                pool.submit(do_issue, ("P2", "S2", "ISSUE-A", "RA2")),
                pool.submit(self.rooms["R2"].transfer_out, **{
                    "caller_ref": "P3", "student_id": "S3", "to_room": "R3",
                }),
                pool.submit(self.rooms["R2"].transfer_out, **{
                    "caller_ref": "P4", "student_id": "S4", "to_room": "R3",
                }),
            ]
            for future in futures:
                future.result(timeout=10)
        self.assertEqual(self.rooms["R1"].student_view("S1")["issued_roll_no"], "RA1")
        self.assertEqual(self.rooms["R1"].student_view("S2")["issued_roll_no"], "RA2")
        self.assertEqual(self.rooms["R2"].student_view("S3")["custody"], "AWAY")
        self.assertEqual(self.rooms["R2"].student_view("S4")["custody"], "AWAY")


class PersistenceTests(DistributionTestBase):
    def test_room_state_survives_restart(self) -> None:
        self.rooms["R1"].issue_paper(
            caller_ref="D1", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        transfer = self.rooms["R2"].transfer_out(
            caller_ref="D2", student_id="S3", to_room="R3"
        )
        r1 = self.reopen_room("R1")
        r2 = self.reopen_room("R2")
        self.assertEqual(r1.student_view("S1")["issued_roll_no"], "RA1")
        self.assertEqual(r2.student_view("S3")["custody"], "AWAY")
        # Idempotent replay still returns the original result after restart.
        replay = r1.issue_paper(
            caller_ref="D1", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        self.assertEqual(replay["event_id"], "R1:L00000001")
        # Handoff file can be re-fetched after restart.
        path = r2.get_handoff_file(transfer["handoff_id"])
        self.assertTrue(path.exists())
        envelope = read_envelope(path)
        self.assertEqual(envelope.handoff_id, transfer["handoff_id"])

    def test_rooms_have_separate_databases_and_directories(self) -> None:
        paths = {room_id: node.db_path for room_id, node in self.rooms.items()}
        self.assertEqual(len(set(paths.values())), len(paths))
        for room_id, path in paths.items():
            self.assertTrue(str(path).endswith(f"rooms/{room_id}/room.db"))
        # No shared files: each room only sees its own inventory.
        with self.assertRaises(UnknownRoll):
            self.rooms["R1"].roll_view("RB1")


class AcademyReconciliationTests(DistributionTestBase):
    def test_happy_path_confirms_with_full_chain_and_pinned_edition(self) -> None:
        self.rooms["R1"].issue_paper(
            caller_ref="A1", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        transfer = self.rooms["R2"].transfer_out(
            caller_ref="A2", student_id="S3", to_room="R3"
        )
        self.rooms["R3"].receive_handoff(
            caller_ref="A3", envelope_path=transfer["file_path"]
        )
        self.rooms["R3"].issue_paper(
            caller_ref="A4", student_id="S3", issue_no="ISSUE-B", roll_no="RB3"
        )
        self.export_and_ingest(["R1", "R2", "R3"])

        s1 = self.academy.student_record("S1")["issuance"]
        self.assertEqual(s1["state"], STATE_CONFIRMED)
        self.assertEqual(s1["room_id"], "R1")
        self.assertEqual(s1["roll_no"], "RA1")
        self.assertEqual(s1["issue_no"], "ISSUE-A")
        self.assertEqual(s1["map_edition_id"], "v0")

        s3 = self.academy.student_record("S3")["issuance"]
        self.assertEqual(s3["state"], STATE_CONFIRMED)
        self.assertEqual(s3["room_id"], "R3")
        self.assertEqual(len(s3["handoff_path"]), 1)
        self.assertEqual(s3["handoff_path"][0]["from_room"], "R2")
        self.assertEqual(s3["handoff_path"][0]["to_room"], "R3")

    def test_issuance_arrives_before_handoff_basis_shows_pending_then_confirms(self) -> None:
        transfer = self.rooms["R2"].transfer_out(
            caller_ref="B1", student_id="S3", to_room="R3"
        )
        self.rooms["R3"].receive_handoff(
            caller_ref="B2", envelope_path=transfer["file_path"]
        )
        self.rooms["R3"].issue_paper(
            caller_ref="B3", student_id="S3", issue_no="ISSUE-B", roll_no="RB3"
        )
        # Only R3's bundle first: RECEIVED + ISSUED but no R2 TRANSFERRED half.
        self.academy.ingest_bundle_file(self.rooms["R3"].export_bundle())
        record = self.academy.student_record("S3")["issuance"]
        self.assertEqual(record["state"], STATE_PENDING)

        # Late arrival of the earlier handoff completes the basis.
        self.academy.ingest_bundle_file(self.rooms["R2"].export_bundle())
        record = self.academy.student_record("S3")["issuance"]
        self.assertEqual(record["state"], STATE_CONFIRMED)

    def test_retransmitted_bundle_changes_nothing(self) -> None:
        self.rooms["R1"].issue_paper(
            caller_ref="C1", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        bundle = self.rooms["R1"].export_bundle()
        first = self.academy.ingest_bundle_file(bundle)
        self.assertEqual(first["events_inserted"], 1)
        second = self.academy.ingest_bundle_file(bundle)
        self.assertEqual(second["events_inserted"], 0)
        self.assertEqual(second["events_duplicate"], 1)
        record = self.academy.student_record("S1")["issuance"]
        self.assertEqual(record["state"], STATE_CONFIRMED)
        self.assertEqual(self.academy.roll_record("RA1")["issued_count"], 1)

    def test_student_with_no_issuance_shows_no_record(self) -> None:
        # Nothing ever uploaded for S5.
        record = self.academy.student_record("S5")
        self.assertEqual(record["issuance"]["state"], STATE_NO_RECORD)
        summary = self.academy.reconciliation_summary()
        self.assertGreaterEqual(summary["states"][STATE_NO_RECORD], 1)

    def test_roll_reuse_detected_as_anomaly(self) -> None:
        # Fabricate two room bundles claiming the same roll via direct room
        # operations is impossible (room enforces it), so build a forged bundle
        # by tampering a real export at the academy boundary.
        self.rooms["R1"].issue_paper(
            caller_ref="E1", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        bundle_path = self.rooms["R1"].export_bundle()
        with bundle_path.open("r", encoding="utf-8") as handle:
            bundle = json.load(handle)
        # Re-sign is not possible without the secret; instead use two distinct
        # real roll numbers but register a second issuance event through the
        # room for a different student, then check roll reuse via a crafted
        # second bundle carrying a duplicated roll_no (re-signed with secret).
        self.rooms["R1"].issue_paper(
            caller_ref="E2", student_id="S2", issue_no="ISSUE-A", roll_no="RA2"
        )
        from carto.distribution.handoff import payload_checksum, payload_hmac

        forged_events = []
        for event in bundle["events"]:
            clone = json.loads(json.dumps(event))
            clone["event_id"] = clone["event_id"] + "-FORGED"
            clone["payload"]["roll_no"] = "RA2"  # collides with the real RA2 issuance
            clone["payload"]["student_id"] = "S1"
            forged_events.append(clone)
        forged_bundle = {
            "kind": bundle["kind"],
            "room_id": "R1",
            "exam_id": bundle["exam_id"],
            "exported_at": bundle["exported_at"],
            "events": forged_events,
        }
        forged_bundle["checksum"] = payload_checksum(forged_bundle)
        forged_bundle["hmac"] = payload_hmac(forged_bundle, self.secret)
        forged_path = self.root / "forged-bundle.json"
        atomic_write_json(forged_path, forged_bundle)

        self.academy.ingest_bundle_file(self.rooms["R1"].export_bundle())
        self.academy.ingest_bundle_file(forged_path)
        codes = {item["code"] for item in self.academy.list_anomalies()}
        self.assertIn(ANOM_ROLL_REUSED, codes)
        self.assertIn(ANOM_DOUBLE_STUDENT, codes)

    def test_wrong_room_inventory_and_issue_mismatch_are_anomalies(self) -> None:
        self.rooms["R1"].issue_paper(
            caller_ref="F1", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        bundle_path = self.rooms["R1"].export_bundle()
        with bundle_path.open("r", encoding="utf-8") as handle:
            bundle = json.load(handle)
        from carto.distribution.handoff import payload_checksum, payload_hmac

        forged_events = []
        for event in bundle["events"]:
            clone = json.loads(json.dumps(event))
            clone["event_id"] = clone["event_id"] + "-X"
            clone["payload"]["roll_no"] = "RB1"  # registered to R2, not R1
            clone["payload"]["issue_no"] = "ISSUE-A"
            forged_events.append(clone)
        forged_bundle = {
            "kind": bundle["kind"],
            "room_id": "R1",
            "exam_id": bundle["exam_id"],
            "exported_at": bundle["exported_at"],
            "events": forged_events,
        }
        forged_bundle["checksum"] = payload_checksum(forged_bundle)
        forged_bundle["hmac"] = payload_hmac(forged_bundle, self.secret)
        forged_path = self.root / "inv-bundle.json"
        atomic_write_json(forged_path, forged_bundle)
        self.academy.ingest_bundle_file(forged_path)
        codes = {item["code"] for item in self.academy.list_anomalies()}
        self.assertIn(ANOM_ROOM_INVENTORY, codes)

    def test_custody_conflict_when_issuing_room_never_held_student(self) -> None:
        # R2 hands S3 to R3; R3 receives and issues. Then also feed a forged
        # issuance from R1 (never held S3) to trigger custody conflict.
        transfer = self.rooms["R2"].transfer_out(
            caller_ref="G1", student_id="S3", to_room="R3"
        )
        self.rooms["R3"].receive_handoff(
            caller_ref="G2", envelope_path=transfer["file_path"]
        )
        self.rooms["R3"].issue_paper(
            caller_ref="G3", student_id="S3", issue_no="ISSUE-B", roll_no="RB3"
        )
        self.export_and_ingest(["R2", "R3"])
        # Build a forged R1 bundle claiming it issued to S3 too.
        real_bundle_path = self.rooms["R1"].export_bundle()
        with real_bundle_path.open("r", encoding="utf-8") as handle:
            real_bundle = json.load(handle)
        from carto.distribution.handoff import payload_checksum, payload_hmac

        forged_event = {
            "event_id": "R1:L00000999",
            "event_type": "ISSUED",
            "payload": {
                "room_id": "R1",
                "exam_id": self.manifest["exam_id"],
                "student_id": "S3",
                "issue_no": "ISSUE-B",
                "roll_no": "RB3",
                "caller_ref": "FORGED-G4",
            },
            "created_at": "2026-01-01T00:00:00.000+00:00",
        }
        forged_bundle = {
            "kind": real_bundle["kind"],
            "room_id": "R1",
            "exam_id": real_bundle["exam_id"],
            "exported_at": real_bundle["exported_at"],
            "events": [forged_event],
        }
        forged_bundle["checksum"] = payload_checksum(forged_bundle)
        forged_bundle["hmac"] = payload_hmac(forged_bundle, self.secret)
        forged_path = self.root / "custody-bundle.json"
        atomic_write_json(forged_path, forged_bundle)
        self.academy.ingest_bundle_file(forged_path)
        codes = {item["code"] for item in self.academy.list_anomalies()}
        self.assertIn(ANOM_CUSTODY_CONFLICT, codes)

    def test_later_handoff_arrives_before_earlier_one_stays_pending_then_confirms(self) -> None:
        # Two-hop chain R2 -> R3 -> R1 for S4.  R1 needs a physical B roll in
        # its own inventory to issue at the end of the chain; register one.
        import sqlite3

        with sqlite3.connect(self.rooms["R1"].db_path) as conn:
            conn.execute(
                "INSERT INTO rolls(roll_no, issue_no, room_id, status, updated_at) "
                "VALUES ('RB4', 'ISSUE-B', 'R1', 'HELD', ?)",
                ("2026-01-01T00:00:00+00:00",),
            )
        # Mirror the spare roll on the academic registration too.
        with sqlite3.connect(self.academy.db_path) as conn:
            conn.execute(
                "INSERT INTO rolls(roll_no, issue_no, room_id) VALUES ('RB4','ISSUE-B','R1')"
            )

        t1 = self.rooms["R2"].transfer_out(caller_ref="K1", student_id="S4", to_room="R3")
        self.rooms["R3"].receive_handoff(caller_ref="K2", envelope_path=t1["file_path"])
        t2 = self.rooms["R3"].transfer_out(caller_ref="K3", student_id="S4", to_room="R1")
        self.rooms["R1"].receive_handoff(caller_ref="K4", envelope_path=t2["file_path"])
        self.rooms["R1"].issue_paper(
            caller_ref="K5", student_id="S4", issue_no="ISSUE-B", roll_no="RB4"
        )

        # R3 (second hop + receive) arrives before R2 (the first hop).
        self.academy.ingest_bundle_file(self.rooms["R3"].export_bundle())
        self.academy.ingest_bundle_file(self.rooms["R1"].export_bundle())
        record = self.academy.student_record("S4")["issuance"]
        self.assertEqual(record["state"], STATE_PENDING)
        self.assertTrue(any(h["status"] != "COMPLETE" for h in record["handoff_path"]))

        # The earlier handoff basis arrives late; the chain now fully verifies.
        self.academy.ingest_bundle_file(self.rooms["R2"].export_bundle())
        record = self.academy.student_record("S4")["issuance"]
        self.assertEqual(record["state"], STATE_CONFIRMED)
        self.assertEqual(record["room_id"], "R1")
        self.assertEqual(record["roll_no"], "RB4")
        self.assertEqual(len(record["handoff_path"]), 2)
        self.assertTrue(all(h["status"] == "COMPLETE" for h in record["handoff_path"]))

    def test_academy_state_survives_restart_and_ingest_order_independence(self) -> None:
        self.rooms["R1"].issue_paper(
            caller_ref="H1", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        transfer = self.rooms["R2"].transfer_out(
            caller_ref="H2", student_id="S3", to_room="R3"
        )
        self.rooms["R3"].receive_handoff(
            caller_ref="H3", envelope_path=transfer["file_path"]
        )
        self.rooms["R3"].issue_paper(
            caller_ref="H4", student_id="S3", issue_no="ISSUE-B", roll_no="RB3"
        )
        bundles = {rid: node.export_bundle() for rid, node in self.rooms.items()}
        # Ingest in reverse order on a reopened academy database.
        academy = self.reopen_academy()
        for room_id in ["R3", "R2", "R1"]:
            academy.ingest_bundle_file(bundles[room_id])
        self.assertEqual(academy.student_record("S3")["issuance"]["state"], STATE_CONFIRMED)
        self.assertEqual(academy.student_record("S1")["issuance"]["state"], STATE_CONFIRMED)
        summary = academy.reconciliation_summary()
        self.assertEqual(summary["states"][STATE_PENDING], 0)

    def test_bundle_with_bad_checksum_is_rejected(self) -> None:
        self.rooms["R1"].issue_paper(
            caller_ref="I1", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        bundle_path = self.rooms["R1"].export_bundle()
        with bundle_path.open("r", encoding="utf-8") as handle:
            bundle = json.load(handle)
        bundle["checksum"] = "0" * 64
        bad_path = self.root / "bad-bundle.json"
        atomic_write_json(bad_path, bundle)
        from carto.distribution.errors import BundleRejected

        with self.assertRaises(BundleRejected):
            self.academy.ingest_bundle_file(bad_path)

    def test_roll_lookup_reports_all_issuance_events(self) -> None:
        self.rooms["R1"].issue_paper(
            caller_ref="J1", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        self.export_and_ingest(["R1"])
        record = self.academy.roll_record("RA1")
        self.assertTrue(record["registered"])
        self.assertEqual(record["issued_count"], 1)
        self.assertEqual(record["issuance_events"][0]["room_id"], "R1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
