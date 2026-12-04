"""HTTP API tests for the make-up testing round backend."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from carto.distribution.academy import Academy  # noqa: E402
from carto.distribution.handoff import new_secret  # noqa: E402
from carto.distribution.room import RoomNode  # noqa: E402
from carto.grading import GradingService  # noqa: E402
from carto.makeup_server import create_server  # noqa: E402

STUDENTS = [
    {"student_id": f"S{i}", "issue_no": "ISSUE-A", "initial_room": "R1",
     "map_edition_id": "v0"}
    for i in range(1, 5)
]
ROLLS = [
    {"roll_no": f"RA{i}", "issue_no": "ISSUE-A", "room_id": "R1"}
    for i in range(1, 5)
]
ANSWERS = {
    "RA1": {"Q1": "8"},   # 2
    "RA2": {"Q1": "7"},   # 3
    "RA3": {"Q1": None},  # 0
    "RA4": {"Q1": "7"},   # 3
}
SEATS = [
    {"seat_no": "SEAT-1", "session_label": "A", "opens_at": 100, "closes_at": 130},
    {"seat_no": "SEAT-2", "session_label": "A", "opens_at": 100, "closes_at": 130},
    {"seat_no": "SEAT-3", "session_label": "B", "opens_at": 200, "closes_at": 230},
    {"seat_no": "SEAT-4", "session_label": "B", "opens_at": 200, "closes_at": 230},
]


class MakeupHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="carto-makeup-http-")
        self.root = Path(self._tmp.name)
        self.provision_world()
        self.server = create_server(self.root, host="127.0.0.1", port=0)
        self.thread = threading.Thread(
            target=self.server.serve_forever, name="carto-makeup-http", daemon=True
        )
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.server.app.close()  # type: ignore[attr-defined]
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def provision_world(self) -> None:
        secret = new_secret()
        academy = Academy.provision(
            self.root, exam_id="EXAM-HTTP-MAKEUP", secret=secret,
            students=STUDENTS, rolls=ROLLS,
            map_issues=[{"issue_no": "ISSUE-A", "map_edition_id": "v0"}],
        )
        room = RoomNode.provision(
            self.root / "rooms", room_id="R1", exam_id="EXAM-HTTP-MAKEUP",
            secret=secret, roster=STUDENTS, rolls=ROLLS,
        )
        for i in range(1, 5):
            room.issue_paper(
                caller_ref=f"I{i}", student_id=f"S{i}",
                issue_no="ISSUE-A", roll_no=f"RA{i}",
            )
        academy.ingest_bundle_file(room.export_bundle())
        grading = GradingService(self.root / "academy", academy=academy)
        grading.register_questions([{"question_no": "Q1", "full_score": 3}])
        grading.create_rule(
            issue_no="ISSUE-A", map_edition_id="v0",
            mappings={"Q1": {"7": 3, "8": 2}},
        )
        for roll, answers in ANSWERS.items():
            grading.register_answer_sheet(roll_no=roll, answers=answers)
        grading.publish_batch(
            publication_no="PUB-1", rolls=[f"RA{i}" for i in range(1, 5)]
        )
        grading.close()
        academy.close()
        room.close()

    def call(self, method: str, path: str, body=None) -> tuple[int, dict]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_full_makeup_flow_over_http(self) -> None:
        status, health = self.call("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(health["ok"])

        # Open the round; cutoff 3 freezes S1 (2) and S3 (0).
        status, rnd = self.call("POST", "/api/makeup/round", {
            "publication_no": "PUB-1", "total_cutoff": 3,
            "seats": SEATS, "round_id": "MAKEUP-HTTP", "minute": 10,
        })
        self.assertEqual(status, 201)
        self.assertEqual(
            sorted(s["student_id"] for s in rnd["eligible_students"]),
            ["S1", "S3"],
        )

        # Ineligible student is refused (409).
        status, err = self.call("POST", "/api/makeup/reservations", {
            "student_id": "S2", "seat_no": "SEAT-1", "minute": 20,
        })
        self.assertEqual(status, 409)
        self.assertEqual(err["error"], "StudentNotEligible")

        status, r1 = self.call("POST", "/api/makeup/reservations", {
            "student_id": "S1", "seat_no": "SEAT-1", "minute": 20,
        })
        self.assertEqual(status, 201)
        voucher1 = r1["voucher_no"]
        status, r3 = self.call("POST", "/api/makeup/reservations", {
            "student_id": "S3", "seat_no": "SEAT-2", "minute": 20,
        })
        self.assertEqual(status, 201)

        # Swap scheme between S1 and S2... S2 is ineligible, so use S1/S3 swap.
        status, scheme = self.call("POST", "/api/makeup/schemes", {
            "submissions": [
                {"student_id": "S1", "targets": ["SEAT-2"]},
                {"student_id": "S3", "targets": ["SEAT-1"]},
            ],
            "deadline_minute": 180, "scheme_id": "SCH-1", "minute": 30,
        })
        self.assertEqual(status, 201)
        self.assertTrue(scheme["scheme_created"])
        self.assertEqual(scheme["deadline_minute"], 100)
        sid = scheme["scheme_id"]

        # Query scheme and confirmation progress.
        status, view = self.call("GET", f"/api/makeup/schemes/{sid}")
        self.assertEqual(status, 200)
        self.assertEqual(view["confirmation_progress"],
                         {"confirmed": 0, "required": 2, "complete": False})

        # Held empty/peer seats: SEAT-1 and SEAT-2 both involved; a third
        # eligible student cannot take them.
        status, held = self.call("GET", "/api/makeup/schemes?pending_only=1")
        self.assertEqual(status, 200)
        self.assertEqual(len(held), 1)

        # Confirm S1 twice (idempotent), then S3 -> swap applies.
        status, _ = self.call("POST", f"/api/makeup/schemes/{sid}/confirmations",
                              {"student_id": "S1", "minute": 40})
        self.assertEqual(status, 200)
        status, _ = self.call("POST", f"/api/makeup/schemes/{sid}/confirmations",
                              {"student_id": "S1", "minute": 41})
        self.assertEqual(status, 200)
        status, applied = self.call("POST", f"/api/makeup/schemes/{sid}/confirmations",
                                    {"student_id": "S3", "minute": 42})
        self.assertEqual(status, 200)
        self.assertEqual(applied["status"], "CONFIRMED")

        status, resv = self.call("GET", "/api/makeup/reservations/student/S1")
        self.assertEqual(status, 200)
        self.assertEqual(resv["seat_no"], "SEAT-2")
        self.assertNotEqual(resv["voucher_no"], voucher1)

        # Old voucher refused; current voucher checks in within the window.
        status, bad = self.call("POST", "/api/makeup/checkins", {
            "student_id": "S1", "voucher_no": voucher1, "minute": 110,
        })
        self.assertEqual(status, 400)
        status, chk = self.call("POST", "/api/makeup/checkins", {
            "student_id": "S1", "voucher_no": resv["voucher_no"], "minute": 110,
        })
        self.assertEqual(status, 201)
        # Repeated check-in returns the same record.
        status, again = self.call("POST", "/api/makeup/checkins", {
            "student_id": "S1", "voucher_no": resv["voucher_no"], "minute": 111,
        })
        self.assertEqual(status, 200)
        self.assertTrue(again["replayed"])
        self.assertEqual(again["checkin_id"], chk["checkin_id"])

        # Query endpoints.
        status, checkins = self.call("GET", "/api/makeup/checkins")
        self.assertEqual(status, 200)
        self.assertEqual(len(checkins), 1)
        status, reservations = self.call("GET", "/api/makeup/reservations?all=1")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(reservations), 2)
        status, events = self.call("GET", "/api/makeup/events")
        self.assertEqual(status, 200)
        self.assertTrue(any(e["kind"] == "SCHEME_APPLIED" for e in events))

    def test_rejection_and_expiry_over_http(self) -> None:
        self.call("POST", "/api/makeup/round", {
            "publication_no": "PUB-1", "total_cutoff": 3,
            "seats": SEATS, "round_id": "MAKEUP-HTTP-2", "minute": 10,
        })
        self.call("POST", "/api/makeup/reservations",
                  {"student_id": "S1", "seat_no": "SEAT-3", "minute": 20})
        status, scheme = self.call("POST", "/api/makeup/schemes", {
            "submissions": [{"student_id": "S1", "targets": ["SEAT-4"]}],
            "deadline_minute": 300, "scheme_id": "SCH-R", "minute": 30,
        })
        self.assertEqual(status, 201)
        # The held empty seat cannot be booked.
        status, err = self.call("POST", "/api/makeup/reservations",
                                {"student_id": "S3", "seat_no": "SEAT-4", "minute": 31})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"], "SeatReserved")
        # Reject -> seat released.
        status, _ = self.call("POST", "/api/makeup/schemes/SCH-R/rejections",
                              {"student_id": "S1", "minute": 32})
        self.assertEqual(status, 200)
        status, booked = self.call("POST", "/api/makeup/reservations",
                                   {"student_id": "S3", "seat_no": "SEAT-4", "minute": 33})
        self.assertEqual(status, 201)
        self.assertEqual(booked["seat_no"], "SEAT-4")
        # Expiry via clock.
        status, clock = self.call("POST", "/api/makeup/clock", {"minute": 130})
        self.assertEqual(status, 200)
        self.assertEqual(clock["clock_minute"], 130)
        # Backwards clock refused.
        status, err = self.call("POST", "/api/makeup/clock", {"minute": 129})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"], "MakeupClockError")


if __name__ == "__main__":
    unittest.main(verbosity=2)
