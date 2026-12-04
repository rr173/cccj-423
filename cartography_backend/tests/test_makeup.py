"""Tests for make-up testing rounds, reservations, group reassignment, check-in.

The suite builds its own small grading world: a provisioned academy with
confirmed paper issuances, answer sheets, rules and a published official
result.  The make-up service then opens a round bound to that publication and
the tests exercise every rule from the task statement, including the
lexicographic group-reassignment choice, pending-scheme reservations,
deadline expiry, voucher rotation and durable restart.
"""

from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from carto.distribution.academy import Academy  # noqa: E402
from carto.distribution.errors import (  # noqa: E402
    CheckInWindowClosed,
    MakeupClockError,
    MakeupPublicationNotFound,
    MakeupRoundAlreadyOpen,
    MakeupSeatInvalid,
    MakeupSeatLimitExceeded,
    NoValidReservation,
    NotSchemeParticipant,
    SchemeAlreadyDecided,
    SchemeExpired,
    SeatNotOpen,
    SeatOccupied,
    SeatReserved,
    StudentAlreadyCheckedIn,
    StudentNotEligible,
)
from carto.distribution.handoff import new_secret  # noqa: E402
from carto.distribution.room import RoomNode  # noqa: E402
from carto.grading import GradingService  # noqa: E402
from carto.makeup import (  # noqa: E402
    RESV_CANCELLED,
    RESV_EXPIRED,
    RESV_SUPERSEDED,
    SCHEME_CANCELLED,
    SCHEME_CONFIRMED,
    SCHEME_EXPIRED,
    SCHEME_PENDING,
    SCHEME_REJECTED,
    MakeupService,
)

# Six students.  With the rule below their totals are:
#   S1=4, S2=3, S3=2, S4=5, S5=0(blank), S6=4
# A cutoff of 4 (strictly below) freezes exactly {S2, S3, S5} as eligible.
STUDENTS = [
    {"student_id": f"S{i}", "issue_no": "ISSUE-A", "initial_room": "R1", "map_edition_id": "v0"}
    for i in range(1, 7)
]
ROLLS = [
    {"roll_no": f"RA{i}", "issue_no": "ISSUE-A", "room_id": "R1"}
    for i in range(1, 7)
]
ANSWERS = {
    "RA1": {"Q1": "8", "Q2": "9"},   # 2 + 2 = 4
    "RA2": {"Q1": "7", "Q2": None},  # 3 + 0 = 3
    "RA3": {"Q1": "8", "Q2": None},  # 2 + 0 = 2
    "RA4": {"Q1": "7", "Q2": "9"},   # 3 + 2 = 5
    "RA5": {"Q1": None, "Q2": None},  # 0
    "RA6": {"Q1": "8", "Q2": "9"},   # 2 + 2 = 4
}
SEATS = [
    {"seat_no": "SEAT-1", "session_label": "A", "opens_at": 100, "closes_at": 130},
    {"seat_no": "SEAT-2", "session_label": "A", "opens_at": 100, "closes_at": 130},
    {"seat_no": "SEAT-3", "session_label": "B", "opens_at": 200, "closes_at": 230},
    {"seat_no": "SEAT-4", "session_label": "B", "opens_at": 200, "closes_at": 230},
]
ELIGIBLE = ["S2", "S3", "S5"]


class MakeupTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="carto-makeup-test-")
        self.root = Path(self._tmp.name)
        self._build_world(self.root)
        self.svc = MakeupService(self.root / "academy", grading=self.grading)

    def _build_world(self, root: Path) -> None:
        self.secret = new_secret()
        self.academy = Academy.provision(
            root,
            exam_id="EXAM-MAKEUP-1",
            secret=self.secret,
            students=STUDENTS,
            rolls=ROLLS,
            map_issues=[{"issue_no": "ISSUE-A", "map_edition_id": "v0"}],
        )
        self.room = RoomNode.provision(
            root / "rooms", room_id="R1", exam_id="EXAM-MAKEUP-1",
            secret=self.secret, roster=STUDENTS, rolls=ROLLS,
        )
        for i in range(1, 7):
            self.room.issue_paper(
                caller_ref=f"ISS-{i}", student_id=f"S{i}",
                issue_no="ISSUE-A", roll_no=f"RA{i}",
            )
        self.academy.ingest_bundle_file(self.room.export_bundle())
        self.grading = GradingService(root / "academy", academy=self.academy)
        self.grading.register_questions(
            [{"question_no": "Q1", "full_score": 3},
             {"question_no": "Q2", "full_score": 2}]
        )
        self.grading.create_rule(
            issue_no="ISSUE-A", map_edition_id="v0",
            mappings={"Q1": {"7": 3, "8": 2}, "Q2": {"9": 2}},
        )
        for roll, answers in ANSWERS.items():
            self.grading.register_answer_sheet(roll_no=roll, answers=answers)
        self.grading.publish_batch(
            publication_no="PUB-MAKEUP-1",
            rolls=[f"RA{i}" for i in range(1, 7)],
        )

    def tearDown(self) -> None:
        self.svc.close()
        self.room.close()
        self._tmp.cleanup()

    def open_round(self, seats=None, cutoff: int = 4) -> dict:
        return self.svc.open_round(
            publication_no="PUB-MAKEUP-1",
            total_cutoff=cutoff,
            seats=seats or SEATS,
            round_id="MAKEUP-1",
            now=10,
        )

    def test_solver_white_box_choice_rules(self) -> None:
        solve = MakeupService._solve
        # Non-participant held seat is never displaceable.
        self.assertEqual(solve(["S1"], {"S1": ["HELD"]}, {"S1": "A"}, set()), {})
        # One empty seat contested in submission order: earlier student wins.
        out = solve(
            ["S1", "S2"], {"S1": ["E"], "S2": ["E"]},
            {"S1": "A", "S2": "B"}, {"E"},
        )
        self.assertEqual(out, {"S1": (1, "E"), "S2": None})
        # Earlier preference wins when counts tie.
        out = solve(["S1"], {"S1": ["E2", "E1"]}, {"S1": "X"}, {"E1", "E2"})
        self.assertEqual(out, {"S1": (1, "E2")})
        # A 3-way cycle with no empty seat is feasible.
        out = solve(
            ["S1", "S2", "S3"],
            {"S1": ["B"], "S2": ["C"], "S3": ["A"]},
            {"S1": "A", "S2": "B", "S3": "C"}, set(),
        )
        self.assertTrue(all(v is not None for v in out.values()))
        # Broken chain ending on a non-participant seat leaves everyone unmoved.
        out = solve(
            ["S1", "S2"],
            {"S1": ["SEAT-S2"], "S2": ["HELD-BY-OTHER"]},
            {"S1": "SEAT-S1", "S2": "SEAT-S2"}, set(),
        )
        self.assertEqual(out, {})
        # Max count dominates lexicographic rank: a size-2 swap beats size 0.
        out = solve(
            ["S1", "S2"],
            {"S1": ["SEAT-S2"], "S2": ["SEAT-S1"]},
            {"S1": "SEAT-S1", "S2": "SEAT-S2"}, set(),
        )
        self.assertEqual(
            out,
            {"S1": (1, "SEAT-S2"), "S2": (1, "SEAT-S1")},
        )

    def _fresh_service(self, round_id: str) -> MakeupService:
        """Build a fully isolated world (own temp root) for sub-scenarios that
        must not share the main test's round or clock."""
        tmp = tempfile.TemporaryDirectory(prefix="carto-makeup-fresh-")
        root = Path(tmp.name)
        self.addCleanup(tmp.cleanup)
        secret = new_secret()
        academy = Academy.provision(
            root,
            exam_id="EXAM-MAKEUP-1",
            secret=secret,
            students=STUDENTS,
            rolls=ROLLS,
            map_issues=[{"issue_no": "ISSUE-A", "map_edition_id": "v0"}],
        )
        room = RoomNode.provision(
            root / "rooms", room_id="R1", exam_id="EXAM-MAKEUP-1",
            secret=secret, roster=STUDENTS, rolls=ROLLS,
        )
        for i in range(1, 7):
            room.issue_paper(
                caller_ref=f"ISS-{i}", student_id=f"S{i}",
                issue_no="ISSUE-A", roll_no=f"RA{i}",
            )
        academy.ingest_bundle_file(room.export_bundle())
        room.close()
        grading = GradingService(root / "academy", academy=academy)
        grading.register_questions(
            [{"question_no": "Q1", "full_score": 3},
             {"question_no": "Q2", "full_score": 2}]
        )
        grading.create_rule(
            issue_no="ISSUE-A", map_edition_id="v0",
            mappings={"Q1": {"7": 3, "8": 2}, "Q2": {"9": 2}},
        )
        for roll, answers in ANSWERS.items():
            grading.register_answer_sheet(roll_no=roll, answers=answers)
        grading.publish_batch(
            publication_no="PUB-MAKEUP-1",
            rolls=[f"RA{i}" for i in range(1, 7)],
        )
        svc = MakeupService(root / "academy", grading=grading)
        svc.open_round(
            publication_no="PUB-MAKEUP-1", total_cutoff=4,
            seats=SEATS, round_id=round_id, now=10,
        )
        return svc

    # ------------------------------------------------- round opening / eligibility

    def test_round_freezes_eligible_list_from_publication(self) -> None:
        view = self.open_round()
        self.assertTrue(view["open"])
        self.assertEqual(
            [item["student_id"] for item in view["eligible_students"]],
            ELIGIBLE,
        )
        # A later publication never changes the frozen round list.
        self.grading.correct_rule(
            issue_no="ISSUE-A", map_edition_id="v0",
            mappings={"Q1": {"7": 3, "8": 0}, "Q2": {"9": 2}},
            note="change scores after the round opened",
        )
        self.grading.publish_batch(
            publication_no="PUB-MAKEUP-2",
            rolls=[f"RA{i}" for i in range(1, 7)],
            require_stable=False,
        )
        view2 = self.svc.round_view()
        self.assertEqual(view2["publication_no"], "PUB-MAKEUP-1")
        self.assertEqual(
            [item["student_id"] for item in view2["eligible_students"]],
            ELIGIBLE,
        )

    def test_round_requires_existing_publication(self) -> None:
        with self.assertRaises(MakeupPublicationNotFound):
            self.svc.open_round(
                publication_no="PUB-NOPE", total_cutoff=4, seats=SEATS, now=1,
            )

    def test_only_one_round_at_a_time(self) -> None:
        self.open_round()
        with self.assertRaises(MakeupRoundAlreadyOpen):
            self.open_round()

    def test_seat_validation_and_limit(self) -> None:
        with self.assertRaises(MakeupSeatInvalid):
            self.open_round(seats=[{"seat_no": "X", "opens_at": 10, "closes_at": 10}])
        with self.assertRaises(MakeupSeatInvalid):
            self.open_round(seats=[{"seat_no": "X", "opens_at": 20, "closes_at": 10}])
        with self.assertRaises(MakeupSeatInvalid):
            self.open_round(seats=[
                {"seat_no": "X", "opens_at": 10, "closes_at": 20},
                {"seat_no": "X", "opens_at": 30, "closes_at": 40},
            ])
        too_many = [
            {"seat_no": f"Z{i}", "opens_at": 10, "closes_at": 20}
            for i in range(41)
        ]
        with self.assertRaises(MakeupSeatLimitExceeded):
            self.open_round(seats=too_many)

    # ------------------------------------------------------------- booking

    def test_booking_rules_and_voucher_numbers(self) -> None:
        self.open_round()
        r2 = self.svc.book_seat(student_id="S2", seat_no="SEAT-1", now=20)
        self.assertEqual(r2["status"], "HELD")
        self.assertTrue(r2["voucher_no"].startswith("VCH-MAKEUP-1-"))
        # Non-eligible student.
        with self.assertRaises(StudentNotEligible):
            self.svc.book_seat(student_id="S1", seat_no="SEAT-2", now=20)
        # Already holds a reservation.
        with self.assertRaises(SeatOccupied):
            self.svc.book_seat(student_id="S2", seat_no="SEAT-2", now=20)
        # Seat occupied.
        with self.assertRaises(SeatOccupied):
            self.svc.book_seat(student_id="S3", seat_no="SEAT-1", now=20)
        # Opening minute stops booking.
        with self.assertRaises(SeatNotOpen):
            self.svc.book_seat(student_id="S3", seat_no="SEAT-1", now=100)
        with self.assertRaises(SeatNotOpen):
            self.svc.book_seat(student_id="S3", seat_no="SEAT-1", now=101)
        # Session B seats still bookable.
        r3 = self.svc.book_seat(student_id="S3", seat_no="SEAT-3", now=150)
        self.assertEqual(r3["seat_no"], "SEAT-3")

    def test_clock_is_monotonic(self) -> None:
        self.open_round()
        self.svc.advance_clock(50)
        with self.assertRaises(MakeupClockError):
            self.svc.advance_clock(49)

    def test_cancel_before_opening_frees_seat(self) -> None:
        self.open_round()
        r2 = self.svc.book_seat(student_id="S2", seat_no="SEAT-1", now=20)
        result = self.svc.cancel_reservation(student_id="S2", now=30)
        self.assertTrue(result["cancelled"])
        self.assertIsNone(self.svc.reservation_for_student("S2"))
        # Seat is free again.
        r3 = self.svc.book_seat(student_id="S3", seat_no="SEAT-1", now=40)
        self.assertEqual(r3["student_id"], "S3")
        all_rows = self.svc.list_reservations(include_closed=True)
        statuses = {row["reservation_id"]: row["status"] for row in all_rows}
        self.assertEqual(statuses[r2["reservation_id"]], RESV_CANCELLED)
        # Cannot cancel after opening.
        with self.assertRaises(SeatNotOpen):
            self.svc.cancel_reservation(student_id="S3", now=100)

    def test_unchecked_reservation_expires_when_session_closes(self) -> None:
        self.open_round()
        r = self.svc.book_seat(student_id="S2", seat_no="SEAT-1", now=20)
        self.svc.advance_clock(130)  # session A closed without check-in
        self.assertIsNone(self.svc.reservation_for_student("S2"))
        rows = {row["reservation_id"]: row["status"]
                for row in self.svc.list_reservations(include_closed=True)}
        self.assertEqual(rows[r["reservation_id"]], RESV_EXPIRED)
        # Expired student may book a still-unopened seat.
        new = self.svc.book_seat(student_id="S2", seat_no="SEAT-3", now=150)
        self.assertEqual(new["seat_no"], "SEAT-3")
        self.assertNotEqual(new["voucher_no"], r["voucher_no"])

    # ----------------------------------------------------- group reassignment

    def test_group_reassignment_swap_and_relay_choice(self) -> None:
        self.open_round()
        self.svc.book_seat(student_id="S2", seat_no="SEAT-1", now=20)
        self.svc.book_seat(student_id="S3", seat_no="SEAT-2", now=20)
        self.svc.book_seat(student_id="S5", seat_no="SEAT-3", now=20)
        # SEAT-4 stays empty.  Submission order S2, S3, S5: a relay chain moves
        # all three into each other's seat with S5 landing on the empty one.
        result = self.svc.create_group_reassignment(
            submissions=[
                {"student_id": "S2", "targets": ["SEAT-2"]},
                {"student_id": "S3", "targets": ["SEAT-3"]},
                {"student_id": "S5", "targets": ["SEAT-4"]},
            ],
            deadline_minute=180,
            scheme_id="SCH-1",
            now=30,
        )
        self.assertTrue(result["scheme_created"])
        self.assertEqual(result["status"], SCHEME_PENDING)
        # Real deadline is min(180, opens SEAT-1/2=100, SEAT-3/4=200) = 100.
        self.assertEqual(result["deadline_minute"], 100)
        moves = {m["student_id"]: (m["from_seat"], m["to_seat"]) for m in result["moves"]}
        self.assertEqual(moves["S2"], ("SEAT-1", "SEAT-2"))
        self.assertEqual(moves["S3"], ("SEAT-2", "SEAT-3"))
        self.assertEqual(moves["S5"], ("SEAT-3", "SEAT-4"))
        self.assertEqual(result["reserved_empty_seats"], ["SEAT-4"])
        # The empty seat is now held by the pending scheme.  S2 has a
        # reservation, so attempting SEAT-4 surfaces the scheme reservation
        # (the seat-level hold is checked before the student-level one).
        with self.assertRaises(SeatReserved):
            self.svc.book_seat(student_id="S2", seat_no="SEAT-4", now=40)

    def test_max_count_then_lexicographic_preference_order(self) -> None:
        self.open_round()
        self.svc.book_seat(student_id="S2", seat_no="SEAT-1", now=20)
        self.svc.book_seat(student_id="S3", seat_no="SEAT-2", now=20)
        # SEAT-3, SEAT-4 empty.  S2's first choice SEAT-2 requires swapping S3
        # out; S3 can take SEAT-3.  A 2-person scheme beats moving S2 alone.
        result = self.svc.create_group_reassignment(
            submissions=[
                {"student_id": "S2", "targets": ["SEAT-2", "SEAT-3"]},
                {"student_id": "S3", "targets": ["SEAT-3", "SEAT-4"]},
            ],
            deadline_minute=180,
            now=30,
        )
        moves = {m["student_id"]: m["to_seat"] for m in result["moves"]}
        self.assertEqual(len(result["moves"]), 2)
        self.assertEqual(moves["S2"], "SEAT-2")  # earlier preference wins the tie
        self.assertEqual(moves["S3"], "SEAT-3")

        # Preference order on an isolated world: both empty seats move one
        # person, so the earlier-ranked target must be chosen.
        svc2 = self._fresh_service("MAKEUP-TIE")
        svc2.book_seat(student_id="S2", seat_no="SEAT-1", now=20)
        out = svc2.create_group_reassignment(
            submissions=[
                {"student_id": "S2", "targets": ["SEAT-4", "SEAT-3"]},
            ],
            deadline_minute=300,
            now=30,
        )
        self.assertEqual(out["moves"][0]["to_seat"], "SEAT-4")
        self.assertEqual(out["moves"][0]["preference_rank"], 1)
        svc2.close()

    def test_not_moving_ranks_after_every_target_and_non_participant_kept(self) -> None:
        self.open_round()
        self.svc.book_seat(student_id="S2", seat_no="SEAT-1", now=20)
        self.svc.book_seat(student_id="S3", seat_no="SEAT-2", now=20)
        # S2 only wants SEAT-2, held by S3 who is NOT in this group: a
        # non-participant cannot be displaced, so S2 stays put -> no scheme.
        result = self.svc.create_group_reassignment(
            submissions=[{"student_id": "S2", "targets": ["SEAT-2"]}],
            deadline_minute=180,
            now=30,
        )
        self.assertFalse(result["scheme_created"])
        self.assertIsNone(result["scheme_id"])
        # Nothing changed or held.
        self.assertEqual(self.svc.reservation_for_student("S2")["seat_no"], "SEAT-1")
        self.svc.book_seat(student_id="S5", seat_no="SEAT-3", now=31)

    def test_scheme_rejects_own_seat_target_and_pending_participant(self) -> None:
        self.open_round()
        self.svc.book_seat(student_id="S2", seat_no="SEAT-1", now=20)
        with self.assertRaises(ValueError):
            self.svc.create_group_reassignment(
                submissions=[{"student_id": "S2", "targets": ["SEAT-1", "SEAT-3"]}],
                deadline_minute=180,
                now=30,
            )
        scheme = self.svc.create_group_reassignment(
            submissions=[{"student_id": "S2", "targets": ["SEAT-3"]}],
            deadline_minute=180,
            now=30,
        )
        self.assertTrue(scheme["scheme_created"])
        # S2 is locked into a pending scheme and cannot join another.
        with self.assertRaises(SchemeAlreadyDecided):
            self.svc.create_group_reassignment(
                submissions=[{"student_id": "S2", "targets": ["SEAT-4"]}],
                deadline_minute=180,
                now=31,
            )
        # Unrelated students and seats remain fully serviceable.
        self.svc.book_seat(student_id="S3", seat_no="SEAT-2", now=32)

    def test_scheme_cannot_be_created_at_or_after_effective_deadline(self) -> None:
        self.open_round()
        self.svc.book_seat(student_id="S2", seat_no="SEAT-1", now=20)
        # Administrator deadline 90, but SEAT-1 opens at 100 and is an involved
        # original seat, so the effective deadline is 90; creating at 90 fails.
        with self.assertRaises(SchemeExpired):
            self.svc.create_group_reassignment(
                submissions=[{"student_id": "S2", "targets": ["SEAT-3"]}],
                deadline_minute=90,
                now=90,
            )

    # -------------------------------------------------- confirm/reject/expiry

    def test_full_confirmation_applies_swap_with_new_vouchers_once(self) -> None:
        self.open_round()
        r2 = self.svc.book_seat(student_id="S2", seat_no="SEAT-1", now=20)
        r3 = self.svc.book_seat(student_id="S3", seat_no="SEAT-2", now=20)
        scheme = self.svc.create_group_reassignment(
            submissions=[
                {"student_id": "S2", "targets": ["SEAT-2"]},
                {"student_id": "S3", "targets": ["SEAT-1"]},
            ],
            deadline_minute=180,
            scheme_id="SCH-SWAP",
            now=30,
        )
        sid = scheme["scheme_id"]
        # Partial confirmation mints no new reservation/voucher.
        self.svc.confirm_scheme(scheme_id=sid, student_id="S2", now=40)
        self.assertEqual(self.svc.reservation_for_student("S2")["seat_no"], "SEAT-1")
        self.assertEqual(
            self.svc.reservation_for_student("S2")["voucher_no"], r2["voucher_no"]
        )
        progress = self.svc.get_scheme(sid)["confirmation_progress"]
        self.assertEqual(progress, {"confirmed": 1, "required": 2, "complete": False})
        # Repeated confirmation is idempotent.
        self.svc.confirm_scheme(scheme_id=sid, student_id="S2", now=41)
        self.assertEqual(self.svc.get_scheme(sid)["confirmation_progress"]["confirmed"], 1)
        self.svc.confirm_scheme(scheme_id=sid, student_id="S3", now=42)
        applied = self.svc.get_scheme(sid)
        self.assertEqual(applied["status"], SCHEME_CONFIRMED)
        self.assertTrue(applied["confirmation_progress"]["complete"])
        new2 = self.svc.reservation_for_student("S2")
        new3 = self.svc.reservation_for_student("S3")
        self.assertEqual(new2["seat_no"], "SEAT-2")
        self.assertEqual(new3["seat_no"], "SEAT-1")
        self.assertNotEqual(new2["voucher_no"], r2["voucher_no"])
        self.assertNotEqual(new3["voucher_no"], r3["voucher_no"])
        # Old rows retained as superseded.
        statuses = {row["reservation_id"]: row["status"]
                    for row in self.svc.list_reservations(include_closed=True)}
        self.assertEqual(statuses[r2["reservation_id"]], RESV_SUPERSEDED)
        self.assertEqual(statuses[r3["reservation_id"]], RESV_SUPERSEDED)
        # Repeating a confirmation after application returns the same state.
        again = self.svc.confirm_scheme(scheme_id=sid, student_id="S2", now=43)
        self.assertEqual(again["status"], SCHEME_CONFIRMED)

    def test_rejection_voids_scheme_and_releases_held_empty_seat(self) -> None:
        self.open_round()
        self.svc.book_seat(student_id="S2", seat_no="SEAT-1", now=20)
        scheme = self.svc.create_group_reassignment(
            submissions=[{"student_id": "S2", "targets": ["SEAT-3"]}],
            deadline_minute=300,
            scheme_id="SCH-R",
            now=30,
        )
        sid = scheme["scheme_id"]
        with self.assertRaises(SeatReserved):
            self.svc.book_seat(student_id="S5", seat_no="SEAT-3", now=31)
        self.svc.reject_scheme(scheme_id=sid, student_id="S2", now=32)
        self.assertEqual(self.svc.get_scheme(sid)["status"], SCHEME_REJECTED)
        # Empty seat released and bookable again.
        booked = self.svc.book_seat(student_id="S5", seat_no="SEAT-3", now=33)
        self.assertEqual(booked["student_id"], "S5")
        # Original reservation untouched.
        self.assertEqual(self.svc.reservation_for_student("S2")["seat_no"], "SEAT-1")
        # Late confirmation on a rejected scheme is refused and changes nothing.
        with self.assertRaises(SchemeAlreadyDecided):
            self.svc.confirm_scheme(scheme_id=sid, student_id="S2", now=34)

    def test_scheme_expires_on_effective_deadline_and_late_confirm_is_dead(self) -> None:
        self.open_round()
        self.svc.book_seat(student_id="S2", seat_no="SEAT-3", now=20)
        scheme = self.svc.create_group_reassignment(
            submissions=[{"student_id": "S2", "targets": ["SEAT-4"]}],
            deadline_minute=300,
            scheme_id="SCH-E",
            now=30,
        )
        # Involved seats open at 200, so the effective deadline is 200.
        self.assertEqual(scheme["deadline_minute"], 200)
        self.svc.advance_clock(200)
        expired = self.svc.get_scheme("SCH-E")
        self.assertEqual(expired["status"], SCHEME_EXPIRED)
        # Held empty seat released: no scheme retains a hold on SEAT-4.
        self.assertEqual(expired["reserved_empty_seats"], [])
        pending = self.svc.list_schemes(pending_only=True)
        self.assertNotIn("SCH-E", [item["scheme_id"] for item in pending])
        # A late confirmation cannot resurrect the expired scheme nor touch
        # any later reservation.
        with self.assertRaises(SchemeExpired):
            self.svc.confirm_scheme(scheme_id="SCH-E", student_id="S2", now=201)

    def test_cancelling_original_reservation_voids_only_that_student(self) -> None:
        self.open_round()
        self.svc.book_seat(student_id="S2", seat_no="SEAT-1", now=20)
        self.svc.book_seat(student_id="S3", seat_no="SEAT-2", now=20)
        scheme = self.svc.create_group_reassignment(
            submissions=[
                {"student_id": "S2", "targets": ["SEAT-2"]},
                {"student_id": "S3", "targets": ["SEAT-1"]},
            ],
            deadline_minute=180,
            scheme_id="SCH-C",
            now=30,
        )
        self.svc.confirm_scheme(scheme_id=scheme["scheme_id"], student_id="S2", now=40)
        result = self.svc.cancel_reservation(student_id="S3", now=50)
        self.assertEqual(result["voided_scheme_id"], "SCH-C")
        self.assertEqual(self.svc.get_scheme("SCH-C")["status"], SCHEME_CANCELLED)
        # Only S3's reservation was cancelled; S2 keeps the original seat.
        self.assertIsNone(self.svc.reservation_for_student("S3"))
        self.assertEqual(self.svc.reservation_for_student("S2")["seat_no"], "SEAT-1")
        # S3 may now book a fresh seat.
        new = self.svc.book_seat(student_id="S3", seat_no="SEAT-3", now=60)
        self.assertEqual(new["seat_no"], "SEAT-3")

    def test_unknown_participant_cannot_confirm(self) -> None:
        self.open_round()
        self.svc.book_seat(student_id="S2", seat_no="SEAT-1", now=20)
        scheme = self.svc.create_group_reassignment(
            submissions=[{"student_id": "S2", "targets": ["SEAT-3"]}],
            deadline_minute=300,
            now=30,
        )
        with self.assertRaises(NotSchemeParticipant):
            self.svc.confirm_scheme(
                scheme_id=scheme["scheme_id"], student_id="S3", now=31
            )

    # --------------------------------------------------------------- check-in

    def test_checkin_window_idempotency_and_voucher_rotation(self) -> None:
        self.open_round()
        r2 = self.svc.book_seat(student_id="S2", seat_no="SEAT-1", now=20)
        # Before opening.
        with self.assertRaises(CheckInWindowClosed):
            self.svc.check_in(student_id="S2", voucher_no=r2["voucher_no"], now=99)
        record = self.svc.check_in(
            student_id="S2", voucher_no=r2["voucher_no"], now=110
        )
        self.assertFalse(record["replayed"])
        # Repeating the same check-in returns the original record.
        again = self.svc.check_in(
            student_id="S2", voucher_no=r2["voucher_no"], now=111
        )
        self.assertTrue(again["replayed"])
        self.assertEqual(again["checkin_id"], record["checkin_id"])
        # Checked-in student can never book again.
        with self.assertRaises(StudentAlreadyCheckedIn):
            self.svc.book_seat(student_id="S2", seat_no="SEAT-3", now=150)
        # A checked-in student holds no HELD reservation and cannot join a
        # group reassignment either.
        with self.assertRaises(NoValidReservation):
            self.svc.create_group_reassignment(
                submissions=[{"student_id": "S2", "targets": ["SEAT-2"]}],
                deadline_minute=180,
                now=120,
            )

        # Voucher rotation on an isolated world: after an effective swap the
        # old voucher is dead and only the new current voucher checks in.
        svc2 = self._fresh_service("MAKEUP-VCH")
        a = svc2.book_seat(student_id="S2", seat_no="SEAT-3", now=20)
        b = svc2.book_seat(student_id="S3", seat_no="SEAT-4", now=20)
        sch = svc2.create_group_reassignment(
            submissions=[
                {"student_id": "S2", "targets": ["SEAT-4"]},
                {"student_id": "S3", "targets": ["SEAT-3"]},
            ],
            deadline_minute=300,
            now=30,
        )
        svc2.confirm_scheme(scheme_id=sch["scheme_id"], student_id="S2", now=31)
        svc2.confirm_scheme(scheme_id=sch["scheme_id"], student_id="S3", now=32)
        new2 = svc2.reservation_for_student("S2")
        self.assertNotEqual(new2["voucher_no"], a["voucher_no"])
        self.assertEqual(new2["seat_no"], "SEAT-4")
        # Old voucher must be refused even though it used to be valid.
        with self.assertRaises(ValueError):
            svc2.check_in(student_id="S2", voucher_no=a["voucher_no"], now=210)
        rec = svc2.check_in(
            student_id="S2", voucher_no=new2["voucher_no"], now=210
        )
        self.assertEqual(rec["seat_no"], "SEAT-4")
        svc2.close()

    def test_checkin_after_session_close_rejected_and_reservation_expired(self) -> None:
        self.open_round()
        r = self.svc.book_seat(student_id="S2", seat_no="SEAT-1", now=20)
        self.svc.advance_clock(130)
        # The reservation already expired at close, so there is no current
        # reservation to check in against.
        self.assertIsNone(self.svc.reservation_for_student("S2"))
        with self.assertRaises(NoValidReservation):
            self.svc.check_in(student_id="S2", voucher_no=r["voucher_no"], now=130)
        # And a stale voucher is rejected within an open window too.
        self.svc.book_seat(student_id="S2", seat_no="SEAT-3", now=150)
        with self.assertRaises(ValueError):
            self.svc.check_in(
                student_id="S2", voucher_no=r["voucher_no"], now=210
            )

    def test_checkin_requires_current_voucher(self) -> None:
        self.open_round()
        self.svc.book_seat(student_id="S2", seat_no="SEAT-3", now=20)
        with self.assertRaises(ValueError):
            self.svc.check_in(student_id="S2", voucher_no="VCH-STALE", now=210)

    # ------------------------------------------------------------- durability

    def test_pending_scheme_survives_restart_and_applies(self) -> None:
        self.open_round()
        self.svc.book_seat(student_id="S2", seat_no="SEAT-3", now=20)
        self.svc.book_seat(student_id="S3", seat_no="SEAT-4", now=20)
        scheme = self.svc.create_group_reassignment(
            submissions=[
                {"student_id": "S2", "targets": ["SEAT-4"]},
                {"student_id": "S3", "targets": ["SEAT-3"]},
            ],
            deadline_minute=300,
            scheme_id="SCH-PERSIST",
            now=30,
        )
        self.svc.confirm_scheme(scheme_id=scheme["scheme_id"], student_id="S2", now=40)
        # Restart: a brand new service over the same durable database.
        self.svc.close()
        reopened = MakeupService(self.root / "academy", grading=self.grading)
        view = reopened.get_scheme("SCH-PERSIST")
        self.assertEqual(view["status"], SCHEME_PENDING)
        self.assertEqual(view["confirmation_progress"]["confirmed"], 1)
        # The target seat is still protected by the pending scheme (it is a
        # peer-held seat in this swap, so booking it reports an occupied seat).
        with self.assertRaises(SeatOccupied):
            reopened.book_seat(student_id="S5", seat_no="SEAT-4", now=41)
        reopened.confirm_scheme(scheme_id="SCH-PERSIST", student_id="S3", now=42)
        self.assertEqual(reopened.reservation_for_student("S2")["seat_no"], "SEAT-4")
        self.assertEqual(reopened.reservation_for_student("S3")["seat_no"], "SEAT-3")
        reopened.close()
        self.svc = MakeupService(self.root / "academy", grading=self.grading)

    def test_restart_sweeps_due_schemes_and_reservations(self) -> None:
        self.open_round()
        self.svc.book_seat(student_id="S2", seat_no="SEAT-3", now=20)
        # An administrator deadline of 150 makes the effective deadline 150,
        # earlier than the 200 opening minute, so expiry at 150 releases the
        # held empty seat while it is still bookable.
        self.svc.create_group_reassignment(
            submissions=[{"student_id": "S2", "targets": ["SEAT-4"]}],
            deadline_minute=150,
            scheme_id="SCH-SWEEP",
            now=30,
        )
        self.svc.close()
        reopened = MakeupService(self.root / "academy", grading=self.grading)
        reopened.advance_clock(150)
        self.assertEqual(reopened.get_scheme("SCH-SWEEP")["status"], SCHEME_EXPIRED)
        # SEAT-4 released and still unopened.
        booked = reopened.book_seat(student_id="S5", seat_no="SEAT-4", now=160)
        self.assertEqual(booked["seat_no"], "SEAT-4")
        reopened.close()
        self.svc = MakeupService(self.root / "academy", grading=self.grading)

    # ------------------------------------------------------------- concurrency

    def test_concurrent_bookings_have_one_serial_explanation(self) -> None:
        self.open_round()
        errors: list[Exception] = []

        def book(student: str) -> None:
            try:
                self.svc.book_seat(student_id=student, seat_no="SEAT-1", now=20)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=book, args=(student,))
            for student in ("S2", "S3", "S5")
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # Exactly one winner, two conflicts; no double booking.
        self.assertEqual(len(errors), 2)
        self.assertTrue(all(isinstance(e, SeatOccupied) for e in errors))
        holders = [
            row["student_id"]
            for row in self.svc.list_reservations()
            if row["seat_no"] == "SEAT-1"
        ]
        self.assertEqual(len(holders), 1)

    def test_concurrent_confirmations_apply_exactly_one_swap(self) -> None:
        self.open_round()
        self.svc.book_seat(student_id="S2", seat_no="SEAT-3", now=20)
        self.svc.book_seat(student_id="S3", seat_no="SEAT-4", now=20)
        scheme = self.svc.create_group_reassignment(
            submissions=[
                {"student_id": "S2", "targets": ["SEAT-4"]},
                {"student_id": "S3", "targets": ["SEAT-3"]},
            ],
            deadline_minute=300,
            now=30,
        )
        errors: list[Exception] = []

        def confirm(student: str) -> None:
            for _ in range(5):  # repeated confirmations from both students
                try:
                    self.svc.confirm_scheme(
                        scheme_id=scheme["scheme_id"], student_id=student, now=40
                    )
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

        threads = [threading.Thread(target=confirm, args=(s,)) for s in ("S2", "S3")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.svc.get_scheme(scheme["scheme_id"])["status"],
                         SCHEME_CONFIRMED)
        # Exactly one HELD reservation per student, on the swapped seats.
        held = {row["student_id"]: row["seat_no"] for row in self.svc.list_reservations()}
        self.assertEqual(held, {"S2": "SEAT-4", "S3": "SEAT-3"})
        # Exactly two new reservations were minted.
        superseded = [
            row for row in self.svc.list_reservations(include_closed=True)
            if row["status"] == RESV_SUPERSEDED
        ]
        self.assertEqual(len(superseded), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
