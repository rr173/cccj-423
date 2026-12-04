import sys
import tempfile
import unittest
from pathlib import Path

from carto import ControlPlane, CorrectionRequest, ExamRequest, MOVE
from carto.errors import PagerCrash
from carto.model import PHASE_NEW_DURABLE, PHASE_OLD_STILL_PRESENT

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ALL_CELLS = ["A1", "A2", "B1", "B2"]


class CrashRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="carto-crash-")
        self.root = Path(self._tmp.name)
        self.control = ControlPlane.bootstrap(self.root)

    def tearDown(self) -> None:
        self.control.close()
        self._tmp.cleanup()

    def test_pager_killed_after_data_before_metadata_restarts_and_resumes(self) -> None:
        alpha_request = CorrectionRequest(
            corner_id="C-ALPHA",
            operation=MOVE,
            expected_cell_id="A1",
            target_cell_id="B2",
            reason="跨盘转籍",
        )
        alpha = self.control.submit_correction(alpha_request, auto_apply=False)
        target_op_id = f"{alpha.corr_id}:target"
        self.control.crash_plan.arm("after_data_before_metadata", target_op_id)

        with self.assertRaises(PagerCrash) as caught:
            self.control.apply_correction(alpha.corr_id)
        self.assertEqual(caught.exception.pager_id, "pager-b")
        self.assertEqual(caught.exception.point, "after_data_before_metadata")

        view = self.control.correction_view(alpha.corr_id)
        self.assertEqual(view["correction"]["status"], "RECOVERING")
        self.assertEqual(view["phase"], PHASE_OLD_STILL_PRESENT)
        self.assertTrue(view["recovery_required"])

        # Before recovery, the current published paper still uses v0 and must
        # not splice the orphaned/uncommitted target entry.
        waiting_paper = self.control.build_exam(
            ExamRequest(cells=ALL_CELLS, unit_id="U-PUZZLE")
        )
        self.assertEqual(waiting_paper.edition_id, "v0")
        waiting_alpha = [i for i in waiting_paper.items if i.corner_id == "C-ALPHA"]
        self.assertEqual(waiting_alpha[0].cell_id, "A1")

        # The crashed pager-b is unavailable, but the independent pager-a still
        # accepts and commits a correction whose cells are both owned by a.
        gamma = self.control.submit_correction(
            CorrectionRequest(
                corner_id="C-GAMMA",
                operation=MOVE,
                expected_cell_id="A2",
                target_cell_id="A1",
                idempotency_key="gamma-while-b-down",
            )
        )
        self.assertEqual(gamma.status, "COMMITTED")
        unrelated_paper = self.control.build_exam(
            ExamRequest(cells=["A1", "A2"], unit_id="U-GEO-1", verify_corr_id=gamma.corr_id)
        )
        self.assertEqual(unrelated_paper.edition_id, gamma.edition_id)
        gamma_item = [i for i in unrelated_paper.items if i.corner_id == "C-GAMMA"][0]
        self.assertEqual(gamma_item.cell_id, "A1")

        # The unrelated later edition must not reveal interrupted Alpha v1.
        current_puzzle = self.control.build_exam(
            ExamRequest(cells=ALL_CELLS, unit_id="U-PUZZLE")
        )
        self.assertEqual(current_puzzle.edition_id, gamma.edition_id)
        alpha_now = [i for i in current_puzzle.items if i.corner_id == "C-ALPHA"][0]
        self.assertEqual(alpha_now.cell_id, "A1")

        # Simulate killing and restarting pager-b from its durable data disk.
        restart_status = self.control.restart_pager("pager-b")
        self.assertTrue(restart_status["metadata_exists"])
        self.assertTrue(self.control.pagers["pager-b"].has_op(target_op_id))

        recovered_view = self.control.correction_view(alpha.corr_id)
        self.assertEqual(recovered_view["phase"], PHASE_NEW_DURABLE)

        # Rerun from the control checkpoint; deterministic op ids prevent dupes.
        resumed = self.control.recover_pending(alpha.corr_id)
        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0]["status"], "COMMITTED")

        final_paper = self.control.build_exam(
            ExamRequest(cells=ALL_CELLS, unit_id="U-PUZZLE", verify_corr_id=alpha.corr_id)
        )
        self.assertEqual(len(final_paper.corner_ids()), len(set(final_paper.corner_ids())))
        alpha_final = [i for i in final_paper.items if i.corner_id == "C-ALPHA"]
        gamma_final = [i for i in final_paper.items if i.corner_id == "C-GAMMA"]
        self.assertEqual(len(alpha_final), 1)
        self.assertEqual(alpha_final[0].cell_id, "B2")
        self.assertEqual(len(gamma_final), 1)
        self.assertEqual(gamma_final[0].cell_id, "A1")
        self.assertEqual(final_paper.cell_counts, {"A1": 2, "A2": 0, "B1": 2, "B2": 2})

        # Old printed issue continues to read the original v0 cell map.
        old_paper = self.control.build_exam(
            ExamRequest(cells=ALL_CELLS, issue_no="ISSUE-PRINT-001")
        )
        old_alpha = [i for i in old_paper.items if i.corner_id == "C-ALPHA"][0]
        old_gamma = [i for i in old_paper.items if i.corner_id == "C-GAMMA"][0]
        self.assertEqual((old_alpha.cell_id, old_gamma.cell_id), ("A1", "A2"))

        # Full process-style reopen: control journal + both pager disks recover.
        self.control.close()
        reopened = ControlPlane.open(self.root)
        try:
            self.assertEqual(reopened.corrections[alpha.corr_id].status, "COMMITTED")
            self.assertEqual(reopened.corrections[gamma.corr_id].status, "COMMITTED")
            reopened_paper = reopened.build_exam(
                ExamRequest(cells=ALL_CELLS, unit_id="U-PUZZLE")
            )
            self.assertEqual(
                {i.corner_id: i.cell_id for i in reopened_paper.items
                 if i.corner_id in {"C-ALPHA", "C-GAMMA"}},
                {"C-ALPHA": "B2", "C-GAMMA": "A1"},
            )
            # The crashed target frame was recovered once and retry found it.
            b_events = reopened.pagers["pager-b"].find_corner("C-ALPHA")
            self.assertEqual([e.op_id for e in b_events].count(target_op_id), 1)
            a_events = reopened.pagers["pager-a"].find_corner("C-GAMMA")
            self.assertEqual(len([e for e in a_events if e.op == "UPSERT"]), 2)
        finally:
            reopened.close()

    def test_crash_after_metadata_before_ack_is_idempotent_on_resume(self) -> None:
        # Build an interrupted saga at the source pager metadata/ack window.
        request = CorrectionRequest("C-BETA", MOVE, "A1", "A2")
        record = self.control.submit_correction(request, auto_apply=False)
        source_op = f"{record.corr_id}:source-remove"
        target_op = f"{record.corr_id}:target"
        # Target is on pager-a (A1 -> A2); arm the source tombstone crash.
        self.control.crash_plan.arm("after_metadata_before_ack", source_op)
        with self.assertRaises(PagerCrash):
            self.control.apply_correction(record.corr_id)

        self.control.restart_pager("pager-a")
        self.assertTrue(self.control.pagers["pager-a"].has_op(target_op))
        self.assertTrue(self.control.pagers["pager-a"].has_op(source_op))
        self.control.recover_pending(record.corr_id)

        paper = self.control.build_exam(
            ExamRequest(cells=["A1", "A2"], unit_id="U-GEO-1", verify_corr_id=record.corr_id)
        )
        beta = [i for i in paper.items if i.corner_id == "C-BETA"]
        self.assertEqual(len(beta), 1)
        self.assertEqual(beta[0].cell_id, "A2")
        events = self.control.pagers["pager-a"].find_corner("C-BETA")
        self.assertEqual(len([e for e in events if e.op_id == source_op]), 1)


    def test_full_control_and_pager_process_reopen_resumes_from_checkpoint(self) -> None:
        record = self.control.submit_correction(
            CorrectionRequest("C-ALPHA", MOVE, "A1", "B2"),
            auto_apply=False,
        )
        target_op = f"{record.corr_id}:target"
        self.control.crash_plan.arm("after_data_before_metadata", target_op)
        with self.assertRaises(PagerCrash):
            self.control.apply_correction(record.corr_id)
        self.assertEqual(self.control.correction_view(record.corr_id)["phase"], PHASE_OLD_STILL_PRESENT)

        # Simulate losing the whole control/pager process and reopening the
        # durable root.  Pager logs and the control journal are the rerun point.
        self.control.close()
        reopened = ControlPlane.open(self.root)
        try:
            self.assertTrue(reopened.pagers["pager-b"].has_op(target_op))
            view = reopened.correction_view(record.corr_id)
            self.assertEqual(view["correction"]["status"], "RECOVERING")
            self.assertEqual(view["phase"], PHASE_NEW_DURABLE)

            reopened.recover_pending(record.corr_id)
            paper = reopened.build_exam(
                ExamRequest(cells=ALL_CELLS, unit_id="U-PUZZLE", verify_corr_id=record.corr_id)
            )
            alpha = [i for i in paper.items if i.corner_id == "C-ALPHA"]
            self.assertEqual(len(alpha), 1)
            self.assertEqual(alpha[0].cell_id, "B2")

            old = reopened.build_exam(
                ExamRequest(cells=ALL_CELLS, issue_no="ISSUE-PRINT-001")
            )
            old_alpha = [i for i in old.items if i.corner_id == "C-ALPHA"][0]
            self.assertEqual(old_alpha.cell_id, "A1")
        finally:
            reopened.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
