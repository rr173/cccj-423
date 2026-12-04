"""Tests for grading, errata, review rounds and result publication."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from carto.distribution.academy import (  # noqa: E402
    STATE_CONFIRMED,
    STATE_PENDING,
    Academy,
)
from carto.distribution.errors import (  # noqa: E402
    AnswerSheetConflict,
    DuplicatePublication,
    IssuanceNotConfirmed,
    PublicationBasisChanged,
    PublicationNotReady,
    QuestionPendingReview,
    ReviewAlreadyPending,
    ReviewAlreadyDecided,
    ReviewNeedsReopen,
    ReviewNotFound,
    RuleAlreadyExists,
    RuleNotFound,
    UnknownQuestion,
)
from carto.distribution.handoff import new_secret  # noqa: E402
from carto.distribution.room import RoomNode  # noqa: E402
from carto.grading import GradingService, ROUND_DECIDED, ROUND_PENDING, ROUND_VOID  # noqa: E402


STUDENTS = [
    {"student_id": "S1", "issue_no": "ISSUE-A", "initial_room": "R1", "map_edition_id": "v0"},
    {"student_id": "S2", "issue_no": "ISSUE-A", "initial_room": "R1", "map_edition_id": "v0"},
]
ROLLS = [
    {"roll_no": "RA1", "issue_no": "ISSUE-A", "room_id": "R1"},
    {"roll_no": "RA2", "issue_no": "ISSUE-A", "room_id": "R1"},
]


class GradingTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="carto-grading-test-")
        self.root = Path(self._tmp.name)
        self.secret = new_secret()
        self.academy = Academy.provision(
            self.root,
            exam_id="EXAM-GRADE-1",
            secret=self.secret,
            students=STUDENTS,
            rolls=ROLLS,
            map_issues=[
                {"issue_no": "ISSUE-A", "map_edition_id": "v0"},
            ],
        )
        self.room = RoomNode.provision(
            self.root / "rooms",
            room_id="R1",
            exam_id="EXAM-GRADE-1",
            secret=self.secret,
            roster=STUDENTS,
            rolls=ROLLS,
        )
        self.room.issue_paper(
            caller_ref="ISS-1", student_id="S1", issue_no="ISSUE-A", roll_no="RA1"
        )
        self.room.issue_paper(
            caller_ref="ISS-2", student_id="S2", issue_no="ISSUE-A", roll_no="RA2"
        )
        self.academy.ingest_bundle_file(self.room.export_bundle())
        self.assert_state_confirmed()

        self.grading = GradingService(self.root / "academy", academy=self.academy)
        self.grading.register_questions(
            [
                {"question_no": "Q1", "full_score": 5},
                {"question_no": "Q2", "full_score": 3},
            ]
        )

    def tearDown(self) -> None:
        self.grading.close()
        self.room.close()
        self._tmp.cleanup()

    def assert_state_confirmed(self) -> None:
        for roll in ("RA1", "RA2"):
            record = self.academy.student_record("S1" if roll == "RA1" else "S2")
            self.assertEqual(record["issuance"]["state"], STATE_CONFIRMED)

    def default_rule(self) -> dict:
        return self.grading.create_rule(
            issue_no="ISSUE-A",
            map_edition_id="v0",
            mappings={"Q1": {"7": 5, "8": 2}, "Q2": {"9": 3}},
        )

    def scores(self, roll_no: str) -> dict[str, int]:
        return {
            item["question_no"]: item["actual_score"]
            for item in self.grading.grade_sheet(roll_no)["items"]
        }

    # ---------------------------------------------------- sheets & rules

    def test_answer_sheet_is_registered_once_and_blank_is_allowed(self) -> None:
        first = self.grading.register_answer_sheet(
            roll_no="RA1", answers={"Q1": "7", "Q2": None}, caller_ref="C-1"
        )
        self.assertFalse(first["replayed"])
        replay = self.grading.register_answer_sheet(
            roll_no="RA1", answers={"Q1": "7", "Q2": None}, caller_ref="C-1"
        )
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["answer_checksum"], first["answer_checksum"])
        # Same content under a different caller reference still replays; the
        # original sheet of a roll is registered exactly once.
        replay2 = self.grading.register_answer_sheet(
            roll_no="RA1", answers={"Q1": "7", "Q2": None}, caller_ref="C-OTHER"
        )
        self.assertTrue(replay2["replayed"])
        with self.assertRaises(AnswerSheetConflict):
            self.grading.register_answer_sheet(
                roll_no="RA1", answers={"Q1": "8", "Q2": None}
            )

    def test_unknown_question_in_answer_or_catalog_is_rejected(self) -> None:
        with self.assertRaises(UnknownQuestion):
            self.grading.register_answer_sheet(roll_no="RA1", answers={"Q9": "1"})

    def test_rule_is_per_issue_and_map_edition(self) -> None:
        self.default_rule()
        with self.assertRaises(RuleAlreadyExists):
            self.grading.create_rule(issue_no="ISSUE-A", map_edition_id="v0")
        # A different pinned map edition is a separate rule set.
        self.grading.create_rule(
            issue_no="ISSUE-A", map_edition_id="v1", mappings={"Q1": {"7": 1}}
        )
        with self.assertRaises(RuleNotFound):
            self.grading.active_rule("ISSUE-B", "v0")
        rules = self.grading.rules_for("ISSUE-A", "v0")
        self.assertEqual(len(rules), 1)

    def test_unlisted_cells_and_blank_answers_score_zero(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "99", "Q2": None})
        self.grading.register_answer_sheet(roll_no="RA2", answers={"Q1": "7", "Q2": "9"})
        self.assertEqual(self.scores("RA1"), {"Q1": 0, "Q2": 0})
        self.assertEqual(self.scores("RA2"), {"Q1": 5, "Q2": 3})

    def test_rule_points_must_be_integer_within_full_score(self) -> None:
        with self.assertRaises(ValueError):
            self.grading.create_rule(
                issue_no="ISSUE-A", map_edition_id="v0", mappings={"Q1": {"7": 6}}
            )
        self.default_rule()
        with self.assertRaises(ValueError):
            self.grading.correct_rule(
                issue_no="ISSUE-A", map_edition_id="v0", mappings={"Q1": {"7": 1.5}}
            )
        with self.assertRaises(ValueError):
            # Lowering the full score below an existing cell's points is invalid.
            self.grading.correct_rule(
                issue_no="ISSUE-A", map_edition_id="v0", full_scores={"Q1": 3}
            )

    def test_rule_correction_keeps_queryable_history(self) -> None:
        original = self.default_rule()
        result = self.grading.correct_rule(
            issue_no="ISSUE-A",
            map_edition_id="v0",
            full_scores={"Q1": 8},
            mappings={"Q1": {"7": 8, "8": 2}},
            note="满分及给分关系更正",
        )
        self.assertEqual(result["old_rule_id"], original["rule_id"])
        old = self.grading.rule_view(original["rule_id"])
        self.assertEqual(old["full_scores"], {"Q1": 5, "Q2": 3})
        self.assertEqual(old["mappings"]["Q1"], {"7": 5, "8": 2})
        new = self.grading.rule_view(result["rule"]["rule_id"])
        self.assertEqual(new["full_scores"]["Q1"], 8)
        errata = self.grading.errata_for("ISSUE-A", "v0")
        self.assertEqual(len(errata), 1)
        self.assertEqual(errata[0]["old_full_scores"]["Q1"], 5)
        self.assertEqual(errata[0]["new_full_scores"]["Q1"], 8)
        self.assertEqual(errata[0]["changed_question_nos"], ["Q1"])

    # ------------------------------------------------ issuance gating

    def test_sheet_may_arrive_before_issuance_is_confirmed_but_scores_may_not(self) -> None:
        # S2's issuance is un-confirmed until the earlier handoff basis arrives.
        # Simulate by isolating the pending state with a second academy view.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            academy = Academy.provision(
                root, exam_id="EXAM-PENDING", secret=self.secret,
                students=[{"student_id": "S9", "issue_no": "ISSUE-B",
                           "initial_room": "R2", "map_edition_id": "v0"}],
                rolls=[{"roll_no": "RB1", "issue_no": "ISSUE-B", "room_id": "R2"},
                       {"roll_no": "RB3", "issue_no": "ISSUE-B", "room_id": "R3"}],
                map_issues=[{"issue_no": "ISSUE-B", "map_edition_id": "v0"}],
            )
            r2 = RoomNode.provision(
                root / "rooms", room_id="R2", exam_id="EXAM-PENDING", secret=self.secret,
                roster=[{"student_id": "S9", "issue_no": "ISSUE-B",
                         "initial_room": "R2", "map_edition_id": "v0"}],
                rolls=[{"roll_no": "RB1", "issue_no": "ISSUE-B", "room_id": "R2"}],
            )
            r3 = RoomNode.provision(
                root / "rooms", room_id="R3", exam_id="EXAM-PENDING", secret=self.secret,
                roster=[], rolls=[{"roll_no": "RB3", "issue_no": "ISSUE-B", "room_id": "R3"}],
            )
            transfer = r2.transfer_out(caller_ref="T1", student_id="S9", to_room="R3")
            r3.receive_handoff(caller_ref="R1", envelope_path=transfer["file_path"])
            r3.issue_paper(caller_ref="I1", student_id="S9", issue_no="ISSUE-B", roll_no="RB3")
            # Ingest the issuing room only: custody basis incomplete -> 待核.
            academy.ingest_bundle_file(r3.export_bundle())
            self.assertEqual(
                academy.student_record("S9")["issuance"]["state"], STATE_PENDING
            )
            grading = GradingService(root / "academy", academy=academy)
            grading.register_questions([{"question_no": "Q1", "full_score": 5}])
            sheet = grading.register_answer_sheet(
                roll_no="RB3", answers={"Q1": "7"}
            )
            self.assertTrue(sheet["registered"])
            with self.assertRaises(IssuanceNotConfirmed):
                grading.request_review(roll_no="RB3", question_no="Q1")
            with self.assertRaises(PublicationNotReady):
                grading.publish_batch(publication_no="P0", rolls=["RB3"])
            # The earlier handoff bundle arrives; now grading may proceed.
            academy.ingest_bundle_file(r2.export_bundle())
            self.assertEqual(
                academy.student_record("S9")["issuance"]["state"], STATE_CONFIRMED
            )
            grading.create_rule(
                issue_no="ISSUE-B", map_edition_id="v0", mappings={"Q1": {"7": 5}}
            )
            scores = {
                item["question_no"]: item["actual_score"]
                for item in grading.grade_sheet("RB3")["items"]
            }
            self.assertEqual(scores, {"Q1": 5})
            grading.close()
            r2.close()
            r3.close()

    def test_issuance_issue_and_edition_must_match_the_sheet(self) -> None:
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
        with self.assertRaises(RuleNotFound):
            self.grading.active_rule("ISSUE-B", "v0")
        # A rule for the right issue/edition grades fine.
        self.default_rule()
        self.assertEqual(self.scores("RA1")["Q1"], 5)

    # ---------------------------------------------------- review rounds

    def test_review_snapshots_answer_full_score_and_automatic_score(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7", "Q2": None})
        review = self.grading.request_review(roll_no="RA1", question_no="Q1")
        self.assertEqual(review["status"], ROUND_PENDING)
        self.assertEqual(review["original_answer"], "7")
        self.assertEqual(review["full_score"], 5)
        self.assertEqual(review["automatic_score"], 5)
        with self.assertRaises(ReviewAlreadyPending):
            self.grading.request_review(roll_no="RA1", question_no="Q1")
        # A different question on the same sheet may also be reviewed.
        second = self.grading.request_review(roll_no="RA1", question_no="Q2")
        self.assertEqual(second["status"], ROUND_PENDING)

    def test_decision_becomes_the_actual_score_and_must_be_in_range(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
        review = self.grading.request_review(roll_no="RA1", question_no="Q1")
        with self.assertRaises(ValueError):
            self.grading.decide_review(
                round_id=review["round_id"], score=6, decided_by="teacher"
            )
        with self.assertRaises(ValueError):
            self.grading.decide_review(
                round_id=review["round_id"], score=1.5, decided_by="teacher"
            )
        decided = self.grading.decide_review(
            round_id=review["round_id"], score=3, decided_by="teacher", note="宽严更正"
        )
        self.assertEqual(decided["status"], ROUND_DECIDED)
        self.assertEqual(decided["decided_score"], 3)
        item = next(
            i for i in self.grading.grade_sheet("RA1")["items"] if i["question_no"] == "Q1"
        )
        self.assertEqual(item["actual_score"], 3)
        self.assertEqual(item["source"], "REVIEW")

    def test_pending_review_blocks_formal_publication(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
        self.grading.register_answer_sheet(roll_no="RA2", answers={"Q1": "8"})
        self.grading.request_review(roll_no="RA1", question_no="Q1")
        with self.assertRaises(QuestionPendingReview):
            self.grading.publish_batch(publication_no="PUB-1", rolls=["RA1", "RA2"])
        # A non-formal preview is still available while pending.
        preview = self.grading.grade_sheet("RA1")
        self.assertEqual(preview["pending_review_questions"], ["Q1"])
        self.grading.decide_review(
            round_id=preview["items"][0]["round_id"], score=4, decided_by="teacher"
        )
        published = self.grading.publish_batch(publication_no="PUB-1", rolls=["RA1", "RA2"])
        self.assertEqual(published["details"]["RA1"]["items"][0]["actual_score"], 4)

    def test_erratum_changing_the_same_answer_voids_decision_even_if_restored(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
        self.grading.register_answer_sheet(roll_no="RA2", answers={"Q1": "8"})
        review = self.grading.request_review(roll_no="RA1", question_no="Q1")
        self.grading.decide_review(
            round_id=review["round_id"], score=3, decided_by="teacher"
        )
        # Erratum that only touches RA2's answer (cell 8) keeps RA1's review.
        self.grading.correct_rule(
            issue_no="ISSUE-A", map_edition_id="v0", mappings={"Q1": {"7": 5, "8": 4}}
        )
        self.assertEqual(self.grading.review_view(review["round_id"])["status"], ROUND_DECIDED)
        self.assertEqual(self.grading.grade_sheet("RA1")["items"][0]["actual_score"], 3)
        # Erratum that changes RA1's answer (cell 7) voids it.
        self.grading.correct_rule(
            issue_no="ISSUE-A", map_edition_id="v0", mappings={"Q1": {"7": 1, "8": 4}}
        )
        voided = self.grading.review_view(review["round_id"])
        self.assertEqual(voided["status"], ROUND_VOID)
        self.assertEqual(voided["voided_by_erratum_id"], "ERR-0002")
        # Restoring the exact old rule must NOT revive the old decision.
        self.grading.correct_rule(
            issue_no="ISSUE-A", map_edition_id="v0", mappings={"Q1": {"7": 5, "8": 4}}
        )
        self.assertEqual(self.grading.review_view(review["round_id"])["status"], ROUND_VOID)
        self.assertEqual(
            self.grading.grade_sheet("RA1")["items"][0]["source"], "AUTO"
        )
        self.assertEqual(self.grading.grade_sheet("RA1")["items"][0]["actual_score"], 5)
        with self.assertRaises(QuestionPendingReview):
            self.grading.publish_batch(publication_no="PUB-1", rolls=["RA1"])

    def test_unfinished_decision_cannot_take_effect_after_erratum(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
        review = self.grading.request_review(roll_no="RA1", question_no="Q1")
        self.grading.correct_rule(
            issue_no="ISSUE-A", map_edition_id="v0", mappings={"Q1": {"7": 4, "8": 2}}
        )
        self.assertEqual(self.grading.review_view(review["round_id"])["status"], ROUND_VOID)
        with self.assertRaises(ReviewNeedsReopen):
            self.grading.decide_review(
                round_id=review["round_id"], score=2, decided_by="teacher"
            )
        with self.assertRaises(QuestionPendingReview):
            self.grading.publish_batch(publication_no="PUB-1", rolls=["RA1"])

    def test_reopen_under_current_rule_then_decide(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
        review = self.grading.request_review(roll_no="RA1", question_no="Q1")
        self.grading.correct_rule(
            issue_no="ISSUE-A", map_edition_id="v0", mappings={"Q1": {"7": 4, "8": 2}}
        )
        reopened = self.grading.reopen_review(roll_no="RA1", question_no="Q1")
        self.assertEqual(reopened["status"], ROUND_PENDING)
        self.assertEqual(reopened["automatic_score"], 4)
        self.assertEqual(reopened["full_score"], 5)
        self.assertEqual(reopened["reopened_from_round_id"], review["round_id"])
        with self.assertRaises(ReviewNotFound):
            self.grading.reopen_review(roll_no="RA2", question_no="Q1")
        decided = self.grading.decide_review(
            round_id=reopened["round_id"], score=2, decided_by="teacher"
        )
        self.assertEqual(decided["status"], ROUND_DECIDED)
        with self.assertRaises(ReviewAlreadyDecided):
            self.grading.request_review(roll_no="RA1", question_no="Q1")
        published = self.grading.publish_batch(publication_no="PUB-2", rolls=["RA1"])
        self.assertEqual(published["details"]["RA1"]["items"][0]["actual_score"], 2)

    def test_erratum_without_any_sheet_effect_keeps_decision(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
        review = self.grading.request_review(roll_no="RA1", question_no="Q1")
        self.grading.decide_review(
            round_id=review["round_id"], score=2, decided_by="teacher"
        )
        # Q1 gains points for cell 1.  Cell 1 is not the answer of any registered
        # sheet in the affected issue, so this erratum is irrelevant to RA1's
        # review even though no sheet answers cell 1.
        self.grading.register_answer_sheet(roll_no="RA2", answers={"Q1": "8"})
        self.grading.correct_rule(
            issue_no="ISSUE-A", map_edition_id="v0", mappings={"Q1": {"1": 5, "7": 5, "8": 2}}
        )
        self.assertEqual(self.grading.review_view(review["round_id"])["status"], ROUND_DECIDED)
        self.assertEqual(self.grading.review_view(review["round_id"])["decided_score"], 2)

    def test_erratum_changing_q1_other_answer_keeps_sheet_review(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
        review = self.grading.request_review(roll_no="RA1", question_no="Q1")
        self.grading.decide_review(
            round_id=review["round_id"], score=2, decided_by="teacher"
        )
        # RA2 answers cell 8; changing cell 8's points must not void RA1.
        self.grading.register_answer_sheet(roll_no="RA2", answers={"Q1": "8"})
        self.grading.correct_rule(
            issue_no="ISSUE-A", map_edition_id="v0", mappings={"Q1": {"7": 5, "8": 4}}
        )
        self.assertEqual(self.grading.review_view(review["round_id"])["status"], ROUND_DECIDED)
        self.assertEqual(self.grading.grade_sheet("RA1")["items"][0]["actual_score"], 2)

    # ---------------------------------------------------- publication

    def test_batch_preparation_and_publication(self) -> None:
        rule = self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7", "Q2": "9"})
        self.grading.register_answer_sheet(roll_no="RA2", answers={"Q1": "8", "Q2": None})
        batch = self.grading.prepare_batch(rolls=["RA1"], publication_no="PUB-9")
        self.assertFalse(batch["visible_until_published"])
        with self.assertRaises(ReviewNotFound):
            self.grading.review_view("RVW-NOPE")
        self.grading.prepare_batch(
            rolls=["RA2"], publication_no="PUB-9", batch_id=batch["batch_id"]
        )
        published = self.grading.publish_batch(publication_no="PUB-9")
        self.assertEqual(set(published["rolls"]), {"RA1", "RA2"})
        self.assertEqual(published["students"]["RA1"]["student_id"], "S1")
        self.assertEqual(published["details"]["RA1"]["total_score"], 8)
        self.assertEqual(published["details"]["RA2"]["total_score"], 2)
        self.assertEqual(published["totals"]["roll_count"], 2)
        self.assertEqual(published["totals"]["total_score"], 10)
        self.assertEqual(published["details"]["RA1"]["rule_id"], rule["rule_id"])
        with self.assertRaises(DuplicatePublication):
            self.grading.publish_batch(publication_no="PUB-9")

    def test_preparation_does_not_block_unrelated_work(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
        self.grading.register_answer_sheet(roll_no="RA2", answers={"Q1": "8"})
        batch = self.grading.prepare_batch(rolls=["RA1"], publication_no="PUB-10")
        # A review on the prepared roll is fine; a rule correction for a
        # different answer is not relevant to the batch.
        self.grading.correct_rule(
            issue_no="ISSUE-A", map_edition_id="v0", mappings={"Q1": {"7": 5, "8": 3}}
        )
        published = self.grading.publish_batch(publication_no="PUB-10")
        self.assertEqual(published["details"]["RA1"]["total_score"], 5)

    def test_effective_relevant_erratum_after_preparation_refuses_publication(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7", "Q2": "9"})
        self.grading.prepare_batch(rolls=["RA1"], publication_no="PUB-11")
        self.grading.correct_rule(
            issue_no="ISSUE-A", map_edition_id="v0", mappings={"Q1": {"7": 1, "8": 2}}
        )
        with self.assertRaises(PublicationBasisChanged):
            self.grading.publish_batch(publication_no="PUB-11")
        current = self.grading.publish_batch(
            publication_no="PUB-11", require_stable=False
        )
        self.assertEqual(current["details"]["RA1"]["total_score"], 4)
        self.assertFalse(current["strict_basis"])
        self.assertEqual(current["details"]["RA1"]["items"][0]["automatic_score"], 1)

    def test_review_decision_after_preparation_refuses_strict_publication(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
        review = self.grading.request_review(roll_no="RA1", question_no="Q1")
        self.grading.decide_review(
            round_id=review["round_id"], score=2, decided_by="teacher"
        )
        self.grading.prepare_batch(rolls=["RA1"], publication_no="PUB-12")
        # Already decided before preparation: publishing works.
        published = self.grading.publish_batch(publication_no="PUB-12")
        self.assertEqual(published["details"]["RA1"]["items"][0]["actual_score"], 2)

        # Now a late review decision on another prepared batch.
        self.grading.register_answer_sheet(roll_no="RA2", answers={"Q1": "8"})
        batch = self.grading.prepare_batch(rolls=["RA2"], publication_no="PUB-13")
        review2 = self.grading.request_review(roll_no="RA2", question_no="Q1")
        # A pending review makes the batch formally unpublishable.
        with self.assertRaises(QuestionPendingReview):
            self.grading.publish_batch(publication_no="PUB-13")
        self.grading.decide_review(
            round_id=review2["round_id"], score=1, decided_by="teacher"
        )
        with self.assertRaises(PublicationBasisChanged):
            self.grading.publish_batch(publication_no="PUB-13")
        published2 = self.grading.publish_batch(
            publication_no="PUB-13", require_stable=False
        )
        self.assertEqual(published2["details"]["RA2"]["items"][0]["actual_score"], 1)

    def test_pending_review_on_a_roll_outside_the_batch_does_not_block(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
        self.grading.register_answer_sheet(roll_no="RA2", answers={"Q1": "8"})
        self.grading.request_review(roll_no="RA2", question_no="Q1")
        published = self.grading.publish_batch(publication_no="PUB-17", rolls=["RA1"])
        self.assertEqual(list(published["rolls"]), ["RA1"])

    def test_unrelated_issue_erratum_does_not_block_publication(self) -> None:
        self.default_rule()
        self.grading.create_rule(
            issue_no="ISSUE-X", map_edition_id="v0", mappings={"Q1": {"7": 1}}
        )
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
        self.grading.prepare_batch(rolls=["RA1"], publication_no="PUB-18")
        self.grading.correct_rule(
            issue_no="ISSUE-X", map_edition_id="v0", mappings={"Q1": {"7": 4}}
        )
        published = self.grading.publish_batch(publication_no="PUB-18")
        self.assertEqual(published["details"]["RA1"]["items"][0]["automatic_score"], 5)

    def test_published_snapshot_records_rule_and_review_basis(self) -> None:
        rule = self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7", "Q2": None})
        review = self.grading.request_review(roll_no="RA1", question_no="Q1")
        self.grading.decide_review(
            round_id=review["round_id"], score=2, decided_by="teacher"
        )
        published = self.grading.publish_batch(publication_no="PUB-19", rolls=["RA1"])
        assert_rule = self.grading.rule_view(rule["rule_id"])
        self.assertEqual(published["details"]["RA1"]["rule_version"], assert_rule["version_no"])
        item = published["details"]["RA1"]["items"][0]
        self.assertEqual(item["source"], "REVIEW")
        self.assertEqual(item["round_id"], review["round_id"])
        self.assertEqual(item["automatic_score"], 5)
        self.assertEqual(item["actual_score"], 2)
        self.assertEqual(item["question_full_score"], 5)
        self.assertEqual(published["students"]["RA1"]["issue_no"], "ISSUE-A")
        self.assertEqual(published["students"]["RA1"]["map_edition_id"], "v0")

    def test_sheet_before_issuance_keeps_order_of_registration(self) -> None:
        # Sheet arrives before the room ledger is ingested at all.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            academy = Academy.provision(
                root, exam_id="EXAM-ORDER", secret=self.secret,
                students=[{"student_id": "S1", "issue_no": "ISSUE-A",
                           "initial_room": "R1", "map_edition_id": "v0"}],
                rolls=[{"roll_no": "RA1", "issue_no": "ISSUE-A", "room_id": "R1"}],
                map_issues=[{"issue_no": "ISSUE-A", "map_edition_id": "v0"}],
            )
            room = RoomNode.provision(
                root / "rooms", room_id="R1", exam_id="EXAM-ORDER", secret=self.secret,
                roster=[{"student_id": "S1", "issue_no": "ISSUE-A",
                         "initial_room": "R1", "map_edition_id": "v0"}],
                rolls=[{"roll_no": "RA1", "issue_no": "ISSUE-A", "room_id": "R1"}],
            )
            grading = GradingService(root / "academy", academy=academy)
            grading.register_questions([{"question_no": "Q1", "full_score": 5}])
            sheet = grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
            self.assertFalse(sheet["replayed"])
            with self.assertRaises(IssuanceNotConfirmed):
                grading.request_review(roll_no="RA1", question_no="Q1")
            room.issue_paper(caller_ref="I1", student_id="S1", issue_no="ISSUE-A", roll_no="RA1")
            academy.ingest_bundle_file(room.export_bundle())
            grading.create_rule(
                issue_no="ISSUE-A", map_edition_id="v0", mappings={"Q1": {"7": 5}}
            )
            scores = {i["question_no"]: i["actual_score"] for i in grading.grade_sheet("RA1")["items"]}
            self.assertEqual(scores, {"Q1": 5})
            grading.close()
            room.close()

    def test_prepare_allows_pending_review_but_publish_requires_it_decided(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
        self.grading.register_answer_sheet(roll_no="RA2", answers={"Q1": "8"})
        review = self.grading.request_review(roll_no="RA1", question_no="Q1")
        # Preparation across several calls proceeds while reviews are pending.
        batch = self.grading.prepare_batch(rolls=["RA1"], publication_no="PUB-20")
        self.grading.prepare_batch(
            rolls=["RA2"], publication_no="PUB-20", batch_id=batch["batch_id"]
        )
        with self.assertRaises(QuestionPendingReview):
            self.grading.publish_batch(publication_no="PUB-20")
        self.grading.decide_review(
            round_id=review["round_id"], score=1, decided_by="teacher"
        )
        # The decision is an effective change of the prepared basis, so the
        # strict publish refuses; re-preparing accepts the current basis.
        with self.assertRaises(PublicationBasisChanged):
            self.grading.publish_batch(publication_no="PUB-20")
        self.grading.prepare_batch(
            rolls=["RA1", "RA2"], publication_no="PUB-20", batch_id=batch["batch_id"]
        )
        published = self.grading.publish_batch(publication_no="PUB-20")
        self.assertEqual(published["details"]["RA1"]["items"][0]["actual_score"], 1)
        self.assertEqual(published["details"]["RA2"]["items"][0]["actual_score"], 2)

    def test_prepare_is_all_or_nothing_when_a_roll_cannot_be_graded(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
        batch = self.grading.prepare_batch(rolls=["RA1"], publication_no="PUB-21")
        # Extending with a roll that has no sheet fails without touching the batch.
        with self.assertRaises(PublicationNotReady):
            self.grading.prepare_batch(
                rolls=["RA2"], publication_no="PUB-21", batch_id=batch["batch_id"]
            )
        self.assertEqual(self.grading.batch_view(batch["batch_id"])["rolls"], ["RA1"])
        published = self.grading.publish_batch(publication_no="PUB-21")
        self.assertEqual(list(published["rolls"]), ["RA1"])

    def test_publication_survives_restart_and_unpublished_parts_stay_invisible(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
        self.grading.register_answer_sheet(roll_no="RA2", answers={"Q1": "8"})
        published = self.grading.publish_batch(publication_no="PUB-14", rolls=["RA1"])
        total = published["details"]["RA1"]["total_score"]
        self.grading.close()

        reopened = GradingService(self.root / "academy")
        try:
            # Inert snapshot survives with the same frozen details.
            view = reopened.publication_view("PUB-14")
            self.assertEqual(view["details"]["RA1"]["total_score"], total)
            self.assertEqual(view["checksum"], published["checksum"])
            # A resubmitted identical sheet replays, and the earlier rule is
            # still queryable by its rule id.
            self.assertTrue(
                reopened.register_answer_sheet(roll_no="RA2", answers={"Q1": "8"})["replayed"]
            )
            self.assertEqual(
                reopened.rule_view("RULE-ISSUE-A-v0-v1")["mappings"]["Q1"],
                {"7": 5, "8": 2},
            )
        finally:
            reopened.close()

    def test_batch_can_be_extended_after_restart(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
        self.grading.register_answer_sheet(roll_no="RA2", answers={"Q1": "8"})
        batch = self.grading.prepare_batch(rolls=["RA1"], publication_no="PUB-15")
        self.grading.close()
        reopened = GradingService(self.root / "academy")
        try:
            next_batch = reopened.prepare_batch(
                rolls=["RA2"], publication_no="PUB-15", batch_id=batch["batch_id"]
            )
            self.assertEqual(next_batch["rolls"], ["RA1", "RA2"])
            published = reopened.publish_batch(publication_no="PUB-15")
            self.assertEqual(set(published["rolls"]), {"RA1", "RA2"})
        finally:
            reopened.close()

    def test_publication_number_query_returns_original_snapshot(self) -> None:
        self.default_rule()
        self.grading.register_answer_sheet(roll_no="RA1", answers={"Q1": "7"})
        published = self.grading.publish_batch(publication_no="PUB-16", rolls=["RA1"])
        # Later changes must not alter the published snapshot.
        self.grading.correct_rule(
            issue_no="ISSUE-A", map_edition_id="v0", mappings={"Q1": {"7": 1}}
        )
        view = self.grading.publication_view("PUB-16")
        self.assertEqual(view["details"], published["details"])
        self.assertEqual(view["checksum"], published["checksum"])
        self.assertEqual(
            view["details"]["RA1"]["items"][0]["automatic_score"], 5
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
