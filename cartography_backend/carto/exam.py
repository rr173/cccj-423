"""Parallel, version-frozen puzzle exam assembly.

An exam request freezes one published edition before any slow read starts.
Each cell is routed to exactly the pager that owns that cell in the frozen
topology/edition.  Cell reads run concurrently; no reader ever acquires locks
on both pagers.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

from .concurrency import parallel_map
from .errors import ExamConsistencyError
from .model import (
    ExamItem,
    ExamPaper,
    FrozenEdition,
    canonical_json,
    new_id,
    now_iso,
)
from .pagers import CellSnapshot


@dataclass
class ExamRequest:
    cells: list[str]
    unit_id: str | None = None
    issue_no: str | None = None
    edition_id: str | None = None
    paper_id: str | None = None
    slow_read_seconds: float = 0.0
    parallel: bool = True
    max_workers: int | None = None
    verify_corr_id: str | None = None

    def fingerprint(self) -> str:
        return canonical_json(
            {
                "cells": self.cells,
                "unit_id": self.unit_id,
                "issue_no": self.issue_no,
                "edition_id": self.edition_id,
                "verify_corr_id": self.verify_corr_id,
            }
        )


class ExamBuilder:
    def __init__(self, control: Any):
        self.control = control

    def build(self, request: ExamRequest) -> ExamPaper:
        if not request.cells:
            raise ValueError("ExamRequest.cells must contain at least one cell")

        # Freeze the edition once, before any disk read or artificial delay.
        frozen: FrozenEdition = self.control.freeze_exam(request)
        cells = list(dict.fromkeys(request.cells))
        self.control.topology.validate_cells(cells)

        def read_cell(cell_id: str) -> tuple[str, CellSnapshot, dict[str, Any]]:
            pager_id = self.control.topology.pager_for_cell(cell_id)
            pager = self.control.pagers[pager_id]
            snapshot = pager.read_cell(
                edition_id=frozen.edition_id,
                edition_seq=frozen.edition_seq,
                cell_id=cell_id,
                slow_seconds=request.slow_read_seconds,
                visible_edition_ids=frozen.edition.visible_edition_ids,
            )
            trace = {
                "cell_id": cell_id,
                "pager_id": pager_id,
                "edition_id": frozen.edition_id,
                "edition_seq": frozen.edition_seq,
                "visible_edition_ids": list(frozen.edition.visible_edition_ids),
                "records": len(snapshot.records),
                "events_scanned": snapshot.events_scanned,
                "elapsed_seconds": round(snapshot.elapsed_seconds, 6),
            }
            return cell_id, snapshot, trace

        if request.parallel and len(cells) > 1:
            read_results = parallel_map(
                cells,
                read_cell,
                max_workers=request.max_workers,
            )
        else:
            read_results = [read_cell(cell_id) for cell_id in cells]

        items: list[ExamItem] = []
        cell_counts: dict[str, int] = {}
        cell_checksums: dict[str, str] = {}
        traces: list[dict[str, Any]] = []
        pager_ids_used: set[str] = set()

        for cell_id, snapshot, trace in read_results:
            pager_ids_used.add(trace["pager_id"])
            traces.append(trace)
            cell_items: list[ExamItem] = []
            for event in snapshot.records:
                if event.x is None or event.y is None:
                    raise ExamConsistencyError(
                        f"UPSERT corner {event.corner_id} in {cell_id} lacks coordinates"
                    )
                item = ExamItem(
                    cell_id=cell_id,
                    pager_id=snapshot.pager_id,
                    corner_id=event.corner_id,
                    label=event.label or event.corner_id,
                    x=float(event.x),
                    y=float(event.y),
                    marker=event.marker,
                    edition_id=frozen.edition_id,
                )
                cell_items.append(item)
                items.append(item)

            cell_counts[cell_id] = len(cell_items)
            digest = hashlib.sha256(
                canonical_json([item.to_dict() for item in cell_items]).encode("utf-8")
            ).hexdigest()
            cell_checksums[cell_id] = digest

        # Cross-cell puzzle invariant: one logical corner appears at most once.
        seen: dict[str, str] = {}
        for item in items:
            previous_cell = seen.get(item.corner_id)
            if previous_cell is not None:
                raise ExamConsistencyError(
                    f"corner {item.corner_id} overlaps in cells {previous_cell} and {item.cell_id} "
                    f"at edition {frozen.edition_id}"
                )
            seen[item.corner_id] = item.cell_id

        if request.verify_corr_id:
            self._verify_correction_transition(request.verify_corr_id, frozen, cells, items)

        paper_id = request.paper_id or new_id("PAPER")
        paper_digest = hashlib.sha256(
            canonical_json(
                {
                    "paper_id": paper_id,
                    "edition_id": frozen.edition_id,
                    "edition_seq": frozen.edition_seq,
                    "cells": cells,
                    "items": [item.to_dict() for item in items],
                }
            ).encode("utf-8")
        ).hexdigest()

        return ExamPaper(
            paper_id=paper_id,
            edition_id=frozen.edition_id,
            edition_seq=frozen.edition_seq,
            freeze_source=frozen.source,
            cells=tuple(cells),
            items=tuple(items),
            cell_counts=cell_counts,
            cell_checksums=cell_checksums,
            paper_checksum=paper_digest,
            created_at=now_iso(),
            parallel=bool(request.parallel and len(cells) > 1),
            query_traces=tuple(traces),
        )

    def _verify_correction_transition(
        self,
        corr_id: str,
        frozen: FrozenEdition,
        cells: list[str],
        items: list[ExamItem],
    ) -> None:
        record = self.control.corrections.get(corr_id)
        if record is None:
            raise ExamConsistencyError(f"verify_corr_id {corr_id} does not exist")
        if record.status != "COMMITTED":
            # Never splice an incomplete correction into a paper.
            raise ExamConsistencyError(
                f"correction {corr_id} is {record.status}, not COMMITTED; cannot verify paper"
            )
        if record.edition_id not in frozen.edition.visible_edition_ids:
            # The frozen paper predates this correction's publication history.
            return
        by_corner = {item.corner_id: item for item in items}
        req = record.request
        if req.operation == "MOVE" and req.target_cell_id in cells:
            target_item = by_corner.get(req.corner_id)
            if target_item is None or target_item.cell_id != req.target_cell_id:
                raise ExamConsistencyError(
                    f"moved corner {req.corner_id} is missing from target cell "
                    f"{req.target_cell_id}"
                )
            if req.expected_cell_id in cells:
                old_item = by_corner.get(req.corner_id)
                if old_item is not None and old_item.cell_id == req.expected_cell_id:
                    raise ExamConsistencyError(
                        f"moved corner {req.corner_id} still overlaps old cell "
                        f"{req.expected_cell_id}"
                    )
        if req.operation == "DELETE" and req.expected_cell_id in cells:
            if req.corner_id in by_corner:
                raise ExamConsistencyError(
                    f"deleted corner {req.corner_id} still appears in {req.expected_cell_id}"
                )
