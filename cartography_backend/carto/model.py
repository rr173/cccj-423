"""Core domain objects and serializable DTOs.

The implementation deliberately uses only the Python standard library so the
crash/recovery and concurrency behavior can be exercised without external
services.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def canonical_json(value: Any) -> str:
    """Deterministic JSON used for checksums and format payloads."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# Correction / migration phases exposed by the control plane.
PHASE_NOT_EFFECTIVE = "NOT_EFFECTIVE"
PHASE_PLANNED = "PLANNED"
PHASE_OLD_STILL_PRESENT = "OLD_STILL_PRESENT"
PHASE_NEW_DURABLE = "NEW_TRANSFERRED_DURABLE"
PHASE_AWAITING_COMMIT = "NEW_TRANSFERRED_AWAITING_COMMIT"
PHASE_COMMITTED = "COMMITTED"
PHASE_RECOVERING = "RECOVERING"
PHASE_FAILED = "FAILED"

CORRECTION_PENDING = "PENDING"
CORRECTION_APPLYING = "APPLYING"
CORRECTION_RECOVERING = "RECOVERING"
CORRECTION_COMMITTED = "COMMITTED"
CORRECTION_FAILED = "FAILED"

OP_UPSERT = "UPSERT"
OP_TOMBSTONE = "TOMBSTONE"

MOVE = "MOVE"
DELETE = "DELETE"

FORMAT_JSONL = "jsonl"
FORMAT_LENGTH_TSV = "length_prefixed_tsv"


@dataclass(frozen=True)
class Corner:
    corner_id: str
    label: str
    x: float
    y: float
    marker: str = "street_intersection"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Cell:
    cell_id: str
    pager_id: str
    title: str = ""
    # Optional rectangular grid bounds in global map coordinates.
    bounds: tuple[float, float, float, float] = (0.0, 0.0, 100.0, 100.0)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["bounds"] = list(self.bounds)
        return data


@dataclass(frozen=True)
class PagerConfig:
    pager_id: str
    format: str
    name: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LearningUnit:
    unit_id: str
    name: str
    cell_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"unit_id": self.unit_id, "name": self.name, "cell_ids": list(self.cell_ids)}


@dataclass(frozen=True)
class Topology:
    pagers: dict[str, PagerConfig]
    cells: dict[str, Cell]
    units: dict[str, LearningUnit]

    def pager_for_cell(self, cell_id: str) -> str:
        try:
            return self.cells[cell_id].pager_id
        except KeyError as exc:
            raise KeyError(f"unknown cell {cell_id!r}") from exc

    def validate_cells(self, cell_ids: Iterable[str]) -> list[str]:
        unknown = [cell_id for cell_id in cell_ids if cell_id not in self.cells]
        if unknown:
            raise KeyError(f"unknown cells: {', '.join(unknown)}")
        return list(cell_ids)

    def affected_units(self, old_cell: str, new_cell: str | None) -> list[str]:
        touched = {old_cell}
        if new_cell is not None:
            touched.add(new_cell)
        return [
            unit.unit_id
            for unit in self.units.values()
            if touched.intersection(unit.cell_ids)
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "pagers": {pid: p.to_dict() for pid, p in self.pagers.items()},
            "cells": {cid: c.to_dict() for cid, c in self.cells.items()},
            "units": {uid: u.to_dict() for uid, u in self.units.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Topology":
        pagers = {pid: PagerConfig(**p) for pid, p in data["pagers"].items()}
        cells = {
            cid: Cell(
                cell_id=c["cell_id"],
                pager_id=c["pager_id"],
                title=c.get("title", ""),
                bounds=tuple(c.get("bounds", [0.0, 0.0, 100.0, 100.0])),
            )
            for cid, c in data["cells"].items()
        }
        units = {
            uid: LearningUnit(unit_id=u["unit_id"], name=u["name"], cell_ids=tuple(u["cell_ids"]))
            for uid, u in data["units"].items()
        }
        return cls(pagers=pagers, cells=cells, units=units)


@dataclass(frozen=True)
class Edition:
    edition_id: str
    seq: int
    kind: str  # seed | correction
    created_at: str
    corr_id: str | None = None
    published: bool = True
    note: str = ""
    # Edition ids whose deltas are visible when reading this frozen edition.
    # This is publication-history based, so an in-flight correction with a lower
    # allocation sequence can never leak into a later-committed unrelated paper.
    visible_edition_ids: tuple[str, ...] = ()
    publish_seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["visible_edition_ids"] = list(self.visible_edition_ids)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Edition":
        data = dict(data)
        visible = data.get("visible_edition_ids", ()) or ()
        data["visible_edition_ids"] = tuple(visible)
        return cls(**data)


@dataclass(frozen=True)
class CornerEvent:
    """One versioned pager record/change in a pager's native append log."""

    op_id: str
    edition_seq: int
    edition_id: str
    cell_id: str
    corner_id: str
    op: str
    ts: str
    corr_id: str | None = None
    label: str = ""
    x: float | None = None
    y: float | None = None
    marker: str = "street_intersection"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CornerEvent":
        return cls(**data)


@dataclass
class CorrectionRequest:
    corner_id: str
    operation: str
    expected_cell_id: str
    target_cell_id: str | None = None
    reason: str = ""
    idempotency_key: str | None = None

    def validate(self) -> None:
        if self.operation not in {MOVE, DELETE}:
            raise ValueError(f"unsupported correction operation {self.operation!r}")
        if not self.corner_id:
            raise ValueError("corner_id is required")
        if not self.expected_cell_id:
            raise ValueError("expected_cell_id is required")
        if self.operation == MOVE and not self.target_cell_id:
            raise ValueError("MOVE correction requires target_cell_id")
        if self.operation == DELETE and self.target_cell_id is not None:
            raise ValueError("DELETE correction must not include target_cell_id")
        if self.operation == MOVE and self.target_cell_id == self.expected_cell_id:
            raise ValueError("target cell must differ from expected cell")


@dataclass
class CorrectionRecord:
    corr_id: str
    request: CorrectionRequest
    created_at: str
    edition_id: str
    edition_seq: int
    status: str = CORRECTION_PENDING
    checkpoints: dict[str, dict[str, Any]] = field(default_factory=dict)
    affected_units: list[str] = field(default_factory=list)
    error: str | None = None
    updated_at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "corr_id": self.corr_id,
            "request": asdict(self.request),
            "created_at": self.created_at,
            "edition_id": self.edition_id,
            "edition_seq": self.edition_seq,
            "status": self.status,
            "checkpoints": self.checkpoints,
            "affected_units": self.affected_units,
            "error": self.error,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CorrectionRecord":
        request_data = data["request"]
        request = CorrectionRequest(**request_data)
        return cls(
            corr_id=data["corr_id"],
            request=request,
            created_at=data["created_at"],
            edition_id=data["edition_id"],
            edition_seq=data["edition_seq"],
            status=data.get("status", CORRECTION_PENDING),
            checkpoints=data.get("checkpoints", {}),
            affected_units=data.get("affected_units", []),
            error=data.get("error"),
            updated_at=data.get("updated_at", now_iso()),
        )


@dataclass(frozen=True)
class ExamItem:
    cell_id: str
    pager_id: str
    corner_id: str
    label: str
    x: float
    y: float
    marker: str
    edition_id: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ExamPaper:
    paper_id: str
    edition_id: str
    edition_seq: int
    freeze_source: str
    cells: tuple[str, ...]
    items: tuple[ExamItem, ...]
    cell_counts: dict[str, int]
    cell_checksums: dict[str, str]
    paper_checksum: str
    created_at: str
    parallel: bool = True
    query_traces: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "paper_id": self.paper_id,
            "edition_id": self.edition_id,
            "edition_seq": self.edition_seq,
            "freeze_source": self.freeze_source,
            "cells": list(self.cells),
            "items": [item.to_dict() for item in self.items],
            "cell_counts": self.cell_counts,
            "cell_checksums": self.cell_checksums,
            "paper_checksum": self.paper_checksum,
            "created_at": self.created_at,
            "parallel": self.parallel,
            "query_traces": list(self.query_traces),
        }

    def corner_ids(self) -> list[str]:
        return [item.corner_id for item in self.items]

    def render_text(self) -> str:
        lines = [
            f"拼图试卷 {self.paper_id}  版号={self.edition_id} (seq={self.edition_seq})",
            f"冻结来源={self.freeze_source}  格={', '.join(self.cells)}",
        ]
        by_cell: dict[str, list[ExamItem]] = {}
        for item in self.items:
            by_cell.setdefault(item.cell_id, []).append(item)
        for cell_id in self.cells:
            lines.append(f"[{cell_id}]")
            for item in by_cell.get(cell_id, []):
                lines.append(
                    f"  - {item.corner_id} {item.label} "
                    f"@({item.x:.1f},{item.y:.1f}) marker={item.marker}"
                )
        return "\n".join(lines)


@dataclass(frozen=True)
class FrozenEdition:
    edition: Edition
    source: str  # current-unit | issue | explicit
    subject_id: str | None = None

    @property
    def edition_id(self) -> str:
        return self.edition.edition_id

    @property
    def edition_seq(self) -> int:
        return self.edition.seq
