"""HTTP API tests for the grading / publication backend."""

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

from carto.grading_server import create_server  # noqa: E402


class GradingHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="carto-grading-http-")
        self.root = Path(self._tmp.name)
        # The server must open a provisioned academy, so provision first and
        # then start the HTTP adapter over the same data root.
        self.provision_files()
        self.server = create_server(self.root, host="127.0.0.1", port=0)
        self.thread = threading.Thread(
            target=self.server.serve_forever, name="carto-grading-http", daemon=True
        )
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.server.app.close()  # type: ignore[attr-defined]
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def call(self, method: str, path: str, body=None) -> tuple[int, dict]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def provision_files(self) -> None:
        from carto.distribution.academy import Academy
        from carto.distribution.handoff import new_secret
        from carto.distribution.room import RoomNode

        self.secret = new_secret()
        students = [
            {"student_id": "S1", "issue_no": "ISSUE-A", "initial_room": "R1", "map_edition_id": "v0"},
        ]
        rolls = [{"roll_no": "RA1", "issue_no": "ISSUE-A", "room_id": "R1"}]
        academy = Academy.provision(
            self.root, exam_id="EXAM-HTTP-1", secret=self.secret,
            students=students, rolls=rolls,
            map_issues=[{"issue_no": "ISSUE-A", "map_edition_id": "v0"}],
        )
        room = RoomNode.provision(
            self.root / "rooms", room_id="R1", exam_id="EXAM-HTTP-1",
            secret=self.secret, roster=students, rolls=rolls,
        )
        room.issue_paper(
            caller_ref="I1", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        academy.ingest_bundle_file(room.export_bundle())
        academy.close()
        room.close()

    def test_full_flow_over_http(self) -> None:
        status, health = self.call("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(health["ok"])

        status, confirmed = self.call("GET", "/api/students/confirmed-issuance?roll_no=RA1")
        self.assertEqual(status, 200)
        self.assertEqual(confirmed["student_id"], "S1")

        status, questions = self.call(
            "POST",
            "/api/questions",
            {"questions": [{"question_no": "Q1", "full_score": 5},
                           {"question_no": "Q2", "full_score": 3}]},
        )
        self.assertEqual(status, 201)
        self.assertEqual(len(questions), 2)

        status, sheet = self.call(
            "POST", "/api/answer-sheets",
            {"roll_no": "RA1", "answers": {"Q1": "7", "Q2": None}, "caller_ref": "SHEET-1"},
        )
        self.assertEqual(status, 201)
        status, replay = self.call(
            "POST", "/api/answer-sheets",
            {"roll_no": "RA1", "answers": {"Q1": "7", "Q2": None}, "caller_ref": "SHEET-1"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(replay["replayed"])
        status, conflict = self.call(
            "POST", "/api/answer-sheets",
            {"roll_no": "RA1", "answers": {"Q1": "9"}},
        )
        self.assertEqual(status, 409)

        status, rule = self.call(
            "POST", "/api/rules",
            {"issue_no": "ISSUE-A", "map_edition_id": "v0",
             "mappings": {"Q1": {"7": 5, "8": 2}, "Q2": {"9": 3}}},
        )
        self.assertEqual(status, 201)
        rule_id = rule["rule_id"]

        status, review = self.call(
            "POST", "/api/reviews", {"roll_no": "RA1", "question_no": "Q1"}
        )
        self.assertEqual(status, 201)
        self.assertEqual(review["automatic_score"], 5)
        round_id = review["round_id"]

        status, score = self.call(
            "POST", f"/api/reviews/round/{round_id}/decide",
            {"score": 3, "decided_by": "teacher"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(score["status"], "DECIDED")

        # Erratal: correct full score + mapping; old rule remains queryable.
        status, correction = self.call(
            "POST", f"/api/rules/ISSUE-A/v0/corrections",
            {"full_scores": {"Q1": 6}, "mappings": {"Q1": {"7": 6, "8": 2}}},
        )
        self.assertEqual(status, 201)
        old_rule_id = correction["old_rule_id"]
        status, old_rule = self.call("GET", f"/api/rules/{old_rule_id}")
        self.assertEqual(status, 200)
        self.assertEqual(old_rule["full_scores"]["Q1"], 5)
        # Changing cell 7 voided the pending->decided review.
        status, voided = self.call("GET", f"/api/reviews/round/{round_id}")
        self.assertEqual(voided["status"], "VOIDED")
        # Attempting to decide a voided round is rejected.
        status, rejected = self.call(
            "POST", f"/api/reviews/round/{round_id}/decide",
            {"score": 4, "decided_by": "teacher"},
        )
        self.assertEqual(status, 409)
        status, published = self.call(
            "POST", "/api/publications", {"publication_no": "PUB-1", "rolls": ["RA1"]}
        )
        self.assertEqual(status, 409)

        status, reopened = self.call(
            "POST", f"/api/reviews/round/{round_id}/reopen", {"requested_by": "teacher"}
        )
        self.assertEqual(status, 201)
        new_round = reopened["round_id"]
        status, decided = self.call(
            "POST", f"/api/reviews/round/{new_round}/decide",
            {"score": 5, "decided_by": "teacher"},
        )
        self.assertEqual(status, 200)

        status, published = self.call(
            "POST", "/api/publications", {"publication_no": "PUB-1", "rolls": ["RA1"]}
        )
        self.assertEqual(status, 201)
        self.assertEqual(published["details"]["RA1"]["items"][0]["actual_score"], 5)
        status, query = self.call("GET", "/api/publications/PUB-1")
        self.assertEqual(status, 200)
        self.assertEqual(query["checksum"], published["checksum"])
        status, duplicate = self.call(
            "POST", "/api/publications", {"publication_no": "PUB-1", "rolls": ["RA1"]}
        )
        self.assertEqual(status, 409)


if __name__ == "__main__":
    unittest.main(verbosity=2)
