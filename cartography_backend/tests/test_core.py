import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from carto import (  # noqa: E402
    ControlPlane,
    CorrectionRequest,
    ExamRequest,
    MOVE,
    DELETE,
)
from carto.model import (  # noqa: E402
    PHASE_NEW_DURABLE,
    PHASE_COMMITTED,
)


ALL_CELLS = ["A1", "A2", "B1", "B2"]


class CoreBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="carto-test-")
        self.root = Path(self._tmp.name)
        self.control = ControlPlane.bootstrap(self.root)

    def tearDown(self) -> None:
        self.control.close()
        self._tmp.cleanup()

    def test_two_pagers_use_different_durable_formats_and_parallel_paper(self) -> None:
        paper = self.control.build_exam(
            ExamRequest(cells=ALL_CELLS, unit_id="U-PUZZLE")
        )
        self.assertEqual(paper.edition_id, "v0")
        self.assertEqual(paper.cell_counts, {"A1": 2, "A2": 1, "B1": 2, "B2": 1})
        self.assertEqual(len(paper.corner_ids()), len(set(paper.corner_ids())))
        self.assertTrue(paper.parallel)
        self.assertEqual({trace["pager_id"] for trace in paper.query_traces}, {"pager-a", "pager-b"})

        jsonl = self.root / "pagers" / "pager-a" / "entries.jsonl"
        tsv = self.root / "pagers" / "pager-b" / "entries.lpts"
        self.assertTrue(jsonl.exists())
        self.assertTrue(tsv.exists())
        self.assertTrue(jsonl.read_bytes().lstrip().startswith(b"{"))
        # Length-prefixed TSV frames begin with a big-endian uint32 length.
        raw = tsv.read_bytes()
        self.assertGreater(len(raw), 4)
        import struct

        first_length = struct.unpack(">I", raw[:4])[0]
        self.assertGreaterEqual(len(raw), 4 + first_length)
        tsv_events = self.control.pagers["pager-b"].format.scan(raw)
        self.assertEqual({event.corner_id for event in tsv_events}, {"C-DELTA", "C-EPSILON", "C-ZETA"})

        sequential = self.control.build_exam(
            ExamRequest(cells=ALL_CELLS, unit_id="U-PUZZLE", parallel=False)
        )
        self.assertEqual(sequential.corner_ids(), paper.corner_ids())

    def test_cross_pager_move_new_edition_but_old_issue_pins_v0(self) -> None:
        correction = self.control.submit_correction(
            CorrectionRequest(
                corner_id="C-ALPHA",
                operation=MOVE,
                expected_cell_id="A1",
                target_cell_id="B2",
                reason="坐标跨格补正",
            )
        )
        self.assertEqual(correction.status, "COMMITTED")
        self.assertEqual(correction.edition_id, "v1")
        self.assertIn("U-PUZZLE", correction.affected_units)

        new_paper = self.control.build_exam(
            ExamRequest(
                cells=ALL_CELLS,
                unit_id="U-PUZZLE",
                verify_corr_id=correction.corr_id,
            )
        )
        self.assertEqual(new_paper.edition_id, "v1")
        self.assertEqual(new_paper.cell_counts, {"A1": 1, "A2": 1, "B1": 2, "B2": 2})
        alpha_items = [item for item in new_paper.items if item.corner_id == "C-ALPHA"]
        self.assertEqual(len(alpha_items), 1)
        self.assertEqual((alpha_items[0].cell_id, alpha_items[0].pager_id), ("B2", "pager-b"))

        old_paper = self.control.build_exam(
            ExamRequest(cells=ALL_CELLS, issue_no="ISSUE-PRINT-001")
        )
        self.assertEqual(old_paper.edition_id, "v0")
        self.assertEqual(old_paper.cell_counts, {"A1": 2, "A2": 1, "B1": 2, "B2": 1})
        old_alpha = [item for item in old_paper.items if item.corner_id == "C-ALPHA"]
        self.assertEqual((old_alpha[0].cell_id, old_alpha[0].pager_id), ("A1", "pager-a"))

        # The old printed issue remains pinned after later corrections too.
        self.control.submit_correction(
            CorrectionRequest(
                corner_id="C-BETA",
                operation=DELETE,
                expected_cell_id="A1",
                reason="删除错误标记",
            )
        )
        old_after_delete = self.control.build_exam(
            ExamRequest(cells=["A1"], issue_no="ISSUE-PRINT-001")
        )
        self.assertEqual([item.corner_id for item in old_after_delete.items], ["C-ALPHA", "C-BETA"])

    def test_delete_marker_is_honored_by_new_unit_edition(self) -> None:
        correction = self.control.submit_correction(
            CorrectionRequest(
                corner_id="C-BETA",
                operation=DELETE,
                expected_cell_id="A1",
                reason="重复/错误标记",
            )
        )
        paper = self.control.build_exam(
            ExamRequest(cells=["A1", "A2"], unit_id="U-GEO-1", verify_corr_id=correction.corr_id)
        )
        self.assertEqual(paper.edition_id, "v1")
        self.assertNotIn("C-BETA", paper.corner_ids())
        self.assertIn("C-ALPHA", paper.corner_ids())

    def test_same_pager_move_only_affects_relevant_units(self) -> None:
        correction = self.control.submit_correction(
            CorrectionRequest(
                corner_id="C-GAMMA",
                operation=MOVE,
                expected_cell_id="A2",
                target_cell_id="A1",
            )
        )
        self.assertEqual(correction.affected_units, ["U-GEO-1", "U-PUZZLE"])
        self.assertEqual(self.control.unit_editions["U-GEO-2"], "v0")
        paper = self.control.build_exam(ExamRequest(cells=["A1", "A2"], unit_id="U-GEO-1"))
        gamma = [item for item in paper.items if item.corner_id == "C-GAMMA"]
        self.assertEqual(gamma[0].cell_id, "A1")

    def test_idempotent_submission_returns_same_correction(self) -> None:
        request = CorrectionRequest(
            corner_id="C-ALPHA",
            operation=MOVE,
            expected_cell_id="A1",
            target_cell_id="A2",
            idempotency_key="alpha-move-001",
        )
        first = self.control.submit_correction(request)
        second = self.control.submit_correction(request)
        self.assertEqual(first.corr_id, second.corr_id)
        self.assertEqual(
            self.control.pagers["pager-a"].get_event(f"{first.corr_id}:target").op_id,
            f"{first.corr_id}:target",
        )

    def test_stale_expected_cell_is_conflicted_and_marked_failed(self) -> None:
        first = self.control.submit_correction(
            CorrectionRequest("C-ALPHA", MOVE, "A1", "B2")
        )
        with self.assertRaises(Exception):
            self.control.submit_correction(
                CorrectionRequest("C-ALPHA", MOVE, "A1", "A2")
            )
        view = self.control.correction_view(
            [cid for cid, r in self.control.corrections.items()
             if r.request.corner_id == "C-ALPHA" and cid != first.corr_id][0]
        )
        self.assertEqual(view["phase"], "FAILED")
        paper = self.control.build_exam(ExamRequest(cells=ALL_CELLS, unit_id="U-PUZZLE"))
        alpha = [i for i in paper.items if i.corner_id == "C-ALPHA"][0]
        self.assertEqual(alpha.cell_id, "B2")

    def test_blocked_saga_exposes_new_durable_phase_but_does_not_publish(self) -> None:
        import threading

        target_seen = threading.Event()
        release_hook = threading.Event()
        phases: list[str] = []

        def hook(control: ControlPlane, payload: dict) -> None:
            if payload["step"] == "TARGET_WRITTEN":
                corr_id = payload["corr_id"]
                phases.append(control.correction_view(corr_id)["phase"])
                target_seen.set()
                self.assertTrue(release_hook.wait(timeout=5))

        control = ControlPlane.bootstrap(self.root, hooks={"checkpoint": hook})
        # Replace setUp control for this isolated test.
        self.control.close()
        self.control = control

        record = control.submit_correction(
            CorrectionRequest("C-ALPHA", MOVE, "A1", "B2"),
            auto_apply=False,
        )
        worker = threading.Thread(target=control.apply_correction, args=(record.corr_id,))
        worker.start()
        self.assertTrue(target_seen.wait(timeout=5))
        self.assertEqual(phases, [PHASE_NEW_DURABLE])
        view = control.correction_view(record.corr_id)
        self.assertEqual(view["phase"], PHASE_NEW_DURABLE)
        self.assertFalse(view["effective"])

        # Current readers still freeze/publish v0; partial v1 is invisible.
        paper = control.build_exam(ExamRequest(cells=ALL_CELLS, unit_id="U-PUZZLE"))
        self.assertEqual(paper.edition_id, "v0")
        alpha = [i for i in paper.items if i.corner_id == "C-ALPHA"][0]
        self.assertEqual(alpha.cell_id, "A1")

        release_hook.set()
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(control.correction_view(record.corr_id)["phase"], PHASE_COMMITTED)

        final = control.build_exam(
            ExamRequest(cells=ALL_CELLS, unit_id="U-PUZZLE", verify_corr_id=record.corr_id)
        )
        self.assertEqual([i.cell_id for i in final.items if i.corner_id == "C-ALPHA"], ["B2"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
