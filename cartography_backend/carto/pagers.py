"""Heterogeneous disk-backed pagers.

Pager A uses append-only JSON Lines.  Pager B uses length-prefixed TSV frames
with a binary length header.  They have separate directories, separate format
adapters, and separate locks.

A pager never takes a lock belonging to another pager.  Reads capture an
immutable tuple of the append-only event log under a very short index lock and
then may sleep/replay without holding the pager lock.
"""

from __future__ import annotations

import json
import os
import struct
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .durable import atomic_write_json
from .errors import PagerCrash, PagerError
from .model import (
    FORMAT_JSONL,
    FORMAT_LENGTH_TSV,
    OP_TOMBSTONE,
    OP_UPSERT,
    CornerEvent,
    now_iso,
)


@dataclass
class CrashPlan:
    """Test/demo fault injection.  Armed faults fire once."""

    armed: dict[str, set[str]] = field(default_factory=dict)
    fired: list[dict[str, str]] = field(default_factory=list)
    _guard: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def arm(self, point: str, op_id: str = "*") -> None:
        with self._guard:
            self.armed.setdefault(point, set()).add(op_id)

    def trigger(self, pager_id: str, point: str, op_id: str) -> None:
        with self._guard:
            ids = self.armed.get(point)
            if not ids:
                return
            if "*" not in ids and op_id not in ids:
                return
            ids.discard("*")
            ids.discard(op_id)
            if not ids:
                del self.armed[point]
            record = {"pager_id": pager_id, "point": point, "op_id": op_id, "ts": now_iso()}
            self.fired.append(record)
        raise PagerCrash(pager_id, point, op_id)


class PagerFormat(Protocol):
    name: str

    def encode(self, event: CornerEvent) -> bytes: ...

    def scan(self, data: bytes) -> list[CornerEvent]: ...


class JsonLinesFormat:
    name = FORMAT_JSONL

    def encode(self, event: CornerEvent) -> bytes:
        return (json.dumps(event.to_dict(), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")

    def scan(self, data: bytes) -> list[CornerEvent]:
        events: list[CornerEvent] = []
        for line_number, raw_line in enumerate(data.split(b"\n"), start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                events.append(CornerEvent.from_dict(json.loads(line.decode("utf-8"))))
            except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
                raise PagerError(f"invalid JSONL frame at line {line_number}: {exc}") from exc
        return events


def _tsv_escape(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("\\", "\\\\").replace("\t", "\\t").replace("\r", "\\r").replace("\n", "\\n")


def _tsv_unescape(value: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            out.append({"t": "\t", "r": "\r", "n": "\n", "\\": "\\"}.get(nxt, nxt))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


class LengthPrefixedTsvFormat:
    """Different on-disk format: big-endian uint32 length + escaped TSV."""

    name = FORMAT_LENGTH_TSV
    fields = (
        "op_id",
        "edition_seq",
        "edition_id",
        "cell_id",
        "corner_id",
        "op",
        "ts",
        "corr_id",
        "label",
        "x",
        "y",
        "marker",
    )

    def encode(self, event: CornerEvent) -> bytes:
        data = event.to_dict()
        values = []
        for key in self.fields:
            value = data.get(key)
            if key in {"edition_seq"}:
                values.append(str(int(value)))
            elif key in {"x", "y"}:
                values.append("" if value is None else repr(float(value)))
            else:
                values.append(_tsv_escape(value))
        payload = "\t".join(values).encode("utf-8")
        return struct.pack(">I", len(payload)) + payload

    def scan(self, data: bytes) -> list[CornerEvent]:
        events: list[CornerEvent] = []
        offset = 0
        frame_number = 0
        while offset < len(data):
            frame_number += 1
            if len(data) - offset < 4:
                raise PagerError(f"truncated length header in TSV frame {frame_number}")
            (length,) = struct.unpack(">I", data[offset : offset + 4])
            offset += 4
            if offset + length > len(data):
                raise PagerError(f"truncated TSV payload in frame {frame_number}")
            payload = data[offset : offset + length].decode("utf-8")
            offset += length
            columns = payload.split("\t")
            if len(columns) != len(self.fields):
                raise PagerError(
                    f"TSV frame {frame_number} has {len(columns)} columns, expected {len(self.fields)}"
                )
            row = dict(zip(self.fields, columns))
            event_data: dict[str, Any] = {
                "op_id": _tsv_unescape(row["op_id"]),
                "edition_seq": int(row["edition_seq"]),
                "edition_id": _tsv_unescape(row["edition_id"]),
                "cell_id": _tsv_unescape(row["cell_id"]),
                "corner_id": _tsv_unescape(row["corner_id"]),
                "op": _tsv_unescape(row["op"]),
                "ts": _tsv_unescape(row["ts"]),
                "corr_id": _tsv_unescape(row["corr_id"]) or None,
                "label": _tsv_unescape(row["label"]),
                "x": float(row["x"]) if row["x"] else None,
                "y": float(row["y"]) if row["y"] else None,
                "marker": _tsv_unescape(row["marker"]),
            }
            events.append(CornerEvent.from_dict(event_data))
        return events


def make_format(format_name: str) -> PagerFormat:
    if format_name == FORMAT_JSONL:
        return JsonLinesFormat()
    if format_name == FORMAT_LENGTH_TSV:
        return LengthPrefixedTsvFormat()
    raise PagerError(f"unknown pager format {format_name!r}")


@dataclass(frozen=True)
class CellSnapshot:
    pager_id: str
    cell_id: str
    edition_id: str
    edition_seq: int
    records: tuple[CornerEvent, ...]
    events_scanned: int
    elapsed_seconds: float
    read_at: str


@dataclass(frozen=True)
class WriteResult:
    event: CornerEvent
    already_present: bool
    recovered_from_log: bool = False


class Pager:
    """One independent disk pager with its own format and durability state."""

    def __init__(
        self,
        pager_id: str,
        format_name: str,
        root: Path | str,
        crash_plan: CrashPlan | None = None,
    ):
        self.pager_id = pager_id
        self.format_name = format_name
        self.root = Path(root) / pager_id
        self.root.mkdir(parents=True, exist_ok=True)
        self.format: PagerFormat = make_format(format_name)
        self.data_path = self.root / (
            "entries.jsonl" if format_name == FORMAT_JSONL else "entries.lpts"
        )
        self.metadata_path = self.root / "metadata.json"
        self.crash_plan = crash_plan or CrashPlan()
        self._lock = threading.RLock()
        self._events: list[CornerEvent] = []
        self._op_index: dict[str, CornerEvent] = {}
        self._data_handle = open(self.data_path, "ab")  # noqa: SIM115 - closed by close()
        self._recover_log()

    @classmethod
    def open(
        cls,
        pager_id: str,
        format_name: str,
        root: Path | str,
        crash_plan: CrashPlan | None = None,
    ) -> "Pager":
        return cls(pager_id, format_name, root, crash_plan)

    def _recover_log(self) -> None:
        """Replay the data log.

        A kill between data append/fsync and metadata replacement leaves the
        complete entry in the native log.  Reopening rebuilds the in-memory
        index and metadata; the deterministic op_id makes retry idempotent.
        """
        if not self.data_path.exists():
            return
        raw = self.data_path.read_bytes()
        events = self.format.scan(raw)
        self._events = events
        self._op_index = {event.op_id: event for event in events}
        self._persist_metadata_locked(recovered=True)

    def _metadata_payload(self, recovered: bool = False) -> dict[str, Any]:
        return {
            "pager_id": self.pager_id,
            "format": self.format_name,
            "recovered_on_open": recovered,
            "event_count": len(self._events),
            "ops": [
                {
                    "op_id": event.op_id,
                    "edition_id": event.edition_id,
                    "edition_seq": event.edition_seq,
                    "cell_id": event.cell_id,
                    "corner_id": event.corner_id,
                    "op": event.op,
                    "corr_id": event.corr_id,
                }
                for event in self._events
            ],
            "updated_at": now_iso(),
        }

    def _persist_metadata_locked(self, recovered: bool = False) -> None:
        atomic_write_json(self.metadata_path, self._metadata_payload(recovered))

    def write_event(self, event: CornerEvent) -> WriteResult:
        with self._lock:
            existing = self._op_index.get(event.op_id)
            if existing is not None:
                # Idempotent retry after an acknowledged/unacknowledged crash.
                self._persist_metadata_locked()
                return WriteResult(event=existing, already_present=True)

            encoded = self.format.encode(event)
            self._data_handle.write(encoded)
            self._data_handle.flush()
            os.fsync(self._data_handle.fileno())

            # Crash window 1: durable data entry exists, metadata not yet saved.
            self.crash_plan.trigger(self.pager_id, "after_data_before_metadata", event.op_id)

            self._events.append(event)
            self._op_index[event.op_id] = event
            self._persist_metadata_locked()

            # Crash window 2: metadata durable, caller has not received ack.
            self.crash_plan.trigger(self.pager_id, "after_metadata_before_ack", event.op_id)

            return WriteResult(event=event, already_present=False)

    def get_event(self, op_id: str) -> CornerEvent | None:
        with self._lock:
            return self._op_index.get(op_id)

    def has_op(self, op_id: str) -> bool:
        with self._lock:
            return op_id in self._op_index

    def read_cell(
        self,
        edition_id: str,
        edition_seq: int,
        cell_id: str,
        slow_seconds: float = 0.0,
        visible_edition_ids: tuple[str, ...] | list[str] | None = None,
    ) -> CellSnapshot:
        started = time.perf_counter()
        # Freeze the local event sequence at request start.  The edition
        # visibility set is also fixed by the control plane before the call.
        with self._lock:
            events = tuple(self._events)
        if slow_seconds:
            time.sleep(max(0.0, slow_seconds))

        visible = set(visible_edition_ids or (edition_id,))
        current: dict[str, CornerEvent] = {}
        for event in events:
            if event.cell_id != cell_id:
                continue
            if event.edition_id not in visible:
                continue
            if event.op == OP_UPSERT:
                current[event.corner_id] = event
            elif event.op == OP_TOMBSTONE:
                current.pop(event.corner_id, None)
            else:
                raise PagerError(f"unknown event op {event.op!r}")

        records = tuple(sorted(current.values(), key=lambda item: item.corner_id))
        return CellSnapshot(
            pager_id=self.pager_id,
            cell_id=cell_id,
            edition_id=edition_id,
            edition_seq=edition_seq,
            records=records,
            events_scanned=len(events),
            elapsed_seconds=time.perf_counter() - started,
            read_at=now_iso(),
        )

    def find_corner(self, corner_id: str) -> list[CornerEvent]:
        """Return all native-log events for a corner across every cell."""
        with self._lock:
            return [event for event in self._events if event.corner_id == corner_id]

    def inspect_corner_in_cell(self, cell_id: str, corner_id: str) -> dict[str, Any]:
        with self._lock:
            matching = [
                event.to_dict()
                for event in self._events
                if event.cell_id == cell_id and event.corner_id == corner_id
            ]
        return {"pager_id": self.pager_id, "cell_id": cell_id, "corner_id": corner_id, "events": matching}

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "pager_id": self.pager_id,
                "format": self.format_name,
                "root": str(self.root),
                "data_path": str(self.data_path),
                "metadata_path": str(self.metadata_path),
                "metadata_exists": self.metadata_path.exists(),
                "event_count": len(self._events),
                "op_count": len(self._op_index),
                "crash_plan_fired": list(self.crash_plan.fired),
            }

    def close(self) -> None:
        with self._lock:
            if self._data_handle.closed:
                return
            try:
                self._data_handle.flush()
            finally:
                self._data_handle.close()
