import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from carto import ControlPlane, CorrectionRequest, ExamRequest, MOVE  # noqa: E402
from carto.model import CornerEvent, OP_UPSERT, now_iso  # noqa: E402

ALL_CELLS = ["A1", "A2", "B1", "B2"]

FINAL_EXPECTED = {
    "C-ALPHA": "B2",   # pager-a A1 -> pager-b B2
    "C-BETA": "A2",    # pager-a internal
    "C-GAMMA": "A1",   # pager-a internal
    "C-DELTA": "B2",   # pager-b internal
    "C-EPSILON": "A1", # pager-b B1 -> pager-a A1
    "C-ZETA": "B1",    # pager-b internal
}

CORRECTIONS = [
    ("C-ALPHA", "A1", "B2"),
    ("C-BETA", "A1", "A2"),
    ("C-GAMMA", "A2", "A1"),
    ("C-DELTA", "B1", "B2"),
    ("C-EPSILON", "B1", "A1"),
    ("C-ZETA", "B2", "B1"),
]


class ConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory(prefix="carto-conc-")
        self.root = Path(self._tmp.name)
        self.control = ControlPlane.bootstrap(self.root)

    def tearDown(self) -> None:
        self.control.close()
        self._tmp.cleanup()

    def test_distinct_corner_corrections_run_in_parallel_without_duplicates(self) -> None:
        def submit(spec: tuple[str, str, str]) -> str:
            corner_id, old_cell, new_cell = spec
            record = self.control.submit_correction(
                CorrectionRequest(corner_id, MOVE, old_cell, new_cell)
            )
            return record.corr_id

        with ThreadPoolExecutor(max_workers=6, thread_name_prefix="correction") as pool:
            corr_ids = list(pool.map(submit, CORRECTIONS))

        self.assertEqual(len(corr_ids), len(set(corr_ids)))
        for corr_id in corr_ids:
            self.assertEqual(self.control.corrections[corr_id].status, "COMMITTED")

        paper = self.control.build_exam(ExamRequest(cells=ALL_CELLS, unit_id="U-PUZZLE"))
        locations = {item.corner_id: item.cell_id for item in paper.items}
        self.assertEqual(locations, FINAL_EXPECTED)
        self.assertEqual(len(paper.corner_ids()), len(set(paper.corner_ids())))

        # Reopen and verify the concurrent commit history is durable.
        self.control.close()
        reopened = ControlPlane.open(self.root)
        try:
            durable_paper = reopened.build_exam(
                ExamRequest(cells=ALL_CELLS, unit_id="U-PUZZLE")
            )
            durable_locations = {item.corner_id: item.cell_id for item in durable_paper.items}
            self.assertEqual(durable_locations, FINAL_EXPECTED)
        finally:
            reopened.close()

    def test_parallel_cell_queries_overlap_and_slow_read_does_not_block_pager_write(self) -> None:
        started = time.perf_counter()
        paper = self.control.build_exam(
            ExamRequest(cells=ALL_CELLS, unit_id="U-PUZZLE", slow_read_seconds=0.15)
        )
        elapsed = time.perf_counter() - started
        self.assertEqual(len(paper.items), 6)
        # Four cells are queried concurrently; sequential slow reads would take
        # about 0.6s even before replay.
        self.assertLess(elapsed, 0.55)

        pager_a = self.control.pagers["pager-a"]
        snapshot_box: dict[str, object] = {}

        def slow_read() -> None:
            snapshot_box["snapshot"] = pager_a.read_cell(
                "v0", 0, "A1", slow_seconds=0.20, visible_edition_ids=("v0",)
            )

        reader = threading.Thread(target=slow_read)
        reader.start()
        time.sleep(0.05)
        # The read has released the short index lock while sleeping.
        pager_a.write_event(
            CornerEvent(
                op_id="test:write-during-slow-read",
                edition_seq=999,
                edition_id="test-unpublished",
                cell_id="A1",
                corner_id="C-TEST-DURING-READ",
                op=OP_UPSERT,
                ts=now_iso(),
                label="并发写入测试",
                x=1.0,
                y=1.0,
            )
        )
        reader.join(timeout=2)
        self.assertFalse(reader.is_alive())
        snapshot = snapshot_box["snapshot"]
        self.assertEqual([r.corner_id for r in snapshot.records], ["C-ALPHA", "C-BETA"])

    def test_many_frozen_readers_keep_old_issue_while_correction_is_blocked(self) -> None:
        target_seen = threading.Event()
        release_hook = threading.Event()

        def checkpoint_hook(control: ControlPlane, payload: dict) -> None:
            if payload["step"] == "TARGET_WRITTEN":
                target_seen.set()
                release_hook.wait(timeout=5)

        self.control.close()
        control = ControlPlane.bootstrap(self.root, hooks={"checkpoint": checkpoint_hook})
        self.control = control

        record = control.submit_correction(
            CorrectionRequest("C-ALPHA", MOVE, "A1", "B2"),
            auto_apply=False,
        )
        worker = threading.Thread(target=control.apply_correction, args=(record.corr_id,))
        worker.start()
        self.assertTrue(target_seen.wait(timeout=5))

        errors: list[BaseException] = []
        papers: list = []

        def old_issue_reader(index: int) -> None:
            try:
                paper = control.build_exam(
                    ExamRequest(
                        cells=ALL_CELLS,
                        issue_no="ISSUE-PRINT-001",
                        slow_read_seconds=0.01,
                        paper_id=f"OLD-READER-{index}",
                    )
                )
                papers.append(paper)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        readers = [threading.Thread(target=old_issue_reader, args=(i,)) for i in range(10)]
        for thread in readers:
            thread.start()
        for thread in readers:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())

        self.assertEqual(errors, [])
        self.assertEqual(len(papers), 10)
        for paper in papers:
            self.assertEqual(paper.edition_id, "v0")
            alpha = [item for item in paper.items if item.corner_id == "C-ALPHA"]
            self.assertEqual(len(alpha), 1)
            self.assertEqual(alpha[0].cell_id, "A1")

        release_hook.set()
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(control.corrections[record.corr_id].status, "COMMITTED")

        new_paper = control.build_exam(
            ExamRequest(cells=ALL_CELLS, unit_id="U-PUZZLE", verify_corr_id=record.corr_id)
        )
        alpha = [item for item in new_paper.items if item.corner_id == "C-ALPHA"][0]
        self.assertEqual(alpha.cell_id, "B2")


if __name__ == "__main__":
    unittest.main(verbosity=2)
