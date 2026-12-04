"""Invigilator room node: durable, autonomous, one database per exam room.

Each room owns an independent SQLite database under its own directory.  Rooms
do not share storage and do not contact the academic-affairs node while the
exam runs: they only read/write their own database and produce handoff
envelope files plus upload bundles.

Concurrency:
* Every mutating operation runs in one ``IMMEDIATE`` transaction with all
  rule checks performed on the locked state, so a paper issuance and a
  handoff-out racing for the same student cannot both succeed.  Students not
  involved in the race keep transacting.
* Each operation carries a caller reference (调用方编号).  Repeating a
  completed operation with the same reference and the same content returns the
  original result/handoff file; the same reference with different content is
  rejected.  A restart or lost reply is therefore safe to retry.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from ..durable import atomic_write_json
from ..model import canonical_json, new_id, now_iso
from .errors import (
    AlreadyProvisioned,
    HandoffRejected,
    IdempotencyConflict,
    IssueMismatch,
    NotCustodian,
    NotProvisioned,
    RollAlreadyIssued,
    RuleViolation,
    StudentAlreadyIssued,
    UnknownRoll,
    UnknownStudent,
)
from .handoff import (
    ENVELOPE_KIND,
    EVENT_ISSUED,
    EVENT_RECEIVED,
    EVENT_TRANSFERRED,
    HandoffEnvelope,
    read_envelope,
    write_envelope,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS roster (
    student_id TEXT PRIMARY KEY,
    issue_no TEXT NOT NULL,
    initial_room TEXT NOT NULL,
    -- HELD: this room currently holds the student and may issue their paper;
    -- AWAY: the student was handed off to another room (they may come back via
    -- a later, correctly chained envelope).
    custody TEXT NOT NULL CHECK (custody IN ('HELD','AWAY')),
    latest_handoff_id TEXT,
    latest_seq INTEGER NOT NULL DEFAULT 0,
    issued_roll_no TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rolls (
    roll_no TEXT PRIMARY KEY,
    issue_no TEXT NOT NULL,
    room_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('HELD','ISSUED')),
    issued_to TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT UNIQUE,
    event_type TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS handoffs_out (
    handoff_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    student_id TEXT NOT NULL,
    to_room TEXT NOT NULL,
    file_path TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS handoffs_in (
    handoff_id TEXT PRIMARY KEY,
    student_id TEXT NOT NULL,
    from_room TEXT NOT NULL,
    seq INTEGER NOT NULL,
    file_path TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency (
    caller_ref TEXT PRIMARY KEY,
    op_type TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    result TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

OP_ISSUE = "ISSUE_PAPER"
OP_TRANSFER_OUT = "TRANSFER_OUT"
OP_RECEIVE = "RECEIVE_HANDOFF"


def _fingerprint(op_type: str, content: dict[str, Any]) -> str:
    return f"{op_type}:{canonical_json(content)}"


class RoomNode:
    """A single exam room with its own persistent database."""

    def __init__(self, room_dir: Path | str) -> None:
        self.room_dir = Path(room_dir)
        self.db_path = self.room_dir / "room.db"
        self.inbox_dir = self.room_dir / "inbox"
        self.outbox_dir = self.room_dir / "outbox"
        self.bundle_dir = self.room_dir / "bundles"
        self._lock = threading.RLock()
        self._conn = self._connect()
        self._load_meta()

    # ---------------------------------------------------------------- setup

    @classmethod
    def provision(
        cls,
        base_dir: Path | str,
        *,
        room_id: str,
        exam_id: str,
        secret: str,
        roster: list[dict[str, str]],
        rolls: list[dict[str, str]],
    ) -> "RoomNode":
        """Create a fresh room database from the academic-affairs manifest."""
        room_dir = Path(base_dir) / room_id
        db_path = room_dir / "room.db"
        if db_path.exists():
            raise AlreadyProvisioned(f"room {room_id!r} already provisioned at {room_dir}")
        room_dir.mkdir(parents=True, exist_ok=True)
        for sub in ("inbox", "outbox", "bundles"):
            (room_dir / sub).mkdir(parents=True, exist_ok=True)
        node = cls(room_dir)
        try:
            with node._tx() as conn:
                conn.executemany(
                    "INSERT INTO meta(key, value) VALUES (?, ?)",
                    [
                        ("room_id", room_id),
                        ("exam_id", exam_id),
                        ("secret", secret),
                        ("provisioned_at", now_iso()),
                    ],
                )
                now = now_iso()
                conn.executemany(
                    """
                    INSERT INTO roster
                        (student_id, issue_no, initial_room, custody, latest_seq, updated_at)
                    VALUES (:student_id, :issue_no, :initial_room, 'HELD', 0, :now)
                    """,
                    [
                        {
                            "student_id": item["student_id"],
                            "issue_no": item["issue_no"],
                            "initial_room": item["initial_room"],
                            "now": now,
                        }
                        for item in roster
                    ],
                )
                conn.executemany(
                    """
                    INSERT INTO rolls(roll_no, issue_no, room_id, status, updated_at)
                    VALUES (:roll_no, :issue_no, :room_id, 'HELD', :now)
                    """,
                    [
                        {
                            "roll_no": item["roll_no"],
                            "issue_no": item["issue_no"],
                            "room_id": room_id,
                            "now": now,
                        }
                        for item in rolls
                    ],
                )
            node._load_meta()
            return node
        except BaseException:
            node.close()
            raise

    @classmethod
    def open(cls, room_dir: Path | str) -> "RoomNode":
        node = cls(room_dir)
        if not node.meta:
            node.close()
            raise NotProvisioned(f"no provisioned room database at {room_dir}")
        return node

    def _connect(self) -> sqlite3.Connection:
        self.room_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            self.db_path,
            timeout=30,
            isolation_level=None,  # explicit BEGIN/COMMIT
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        return conn

    def _load_meta(self) -> None:
        if not self.db_path.exists():
            self.meta: dict[str, str] = {}
            return
        rows = self._conn.execute("SELECT key, value FROM meta").fetchall()
        self.meta = {row["key"]: row["value"] for row in rows}

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @property
    def room_id(self) -> str:
        return self.meta.get("room_id", "")

    @property
    def exam_id(self) -> str:
        return self.meta.get("exam_id", "")

    # ------------------------------------------------------------- plumbing

    class _Tx:
        def __init__(self, conn: sqlite3.Connection):
            self.conn = conn

        def __enter__(self) -> sqlite3.Connection:
            self.conn.execute("BEGIN IMMEDIATE")
            return self.conn

        def __exit__(self, exc_type, exc, tb) -> None:
            if exc_type is None:
                self.conn.execute("COMMIT")
            else:
                self.conn.execute("ROLLBACK")

    def _tx(self) -> "_Tx":
        return RoomNode._Tx(self._conn)

    def _idempotency_lookup(
        self,
        conn: sqlite3.Connection,
        caller_ref: str,
        op_type: str,
        content: dict[str, Any],
    ) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT op_type, fingerprint, result FROM idempotency WHERE caller_ref = ?",
            (caller_ref,),
        ).fetchone()
        if row is None:
            return None
        fingerprint = _fingerprint(op_type, content)
        if row["op_type"] != op_type or row["fingerprint"] != fingerprint:
            raise IdempotencyConflict(
                f"caller_ref {caller_ref!r} was already used with different content"
            )
        return json.loads(row["result"])

    def _store_idempotency(
        self,
        conn: sqlite3.Connection,
        caller_ref: str,
        op_type: str,
        content: dict[str, Any],
        result: dict[str, Any],
    ) -> None:
        conn.execute(
            """
            INSERT INTO idempotency(caller_ref, op_type, fingerprint, result, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (caller_ref, op_type, _fingerprint(op_type, content), json.dumps(result, ensure_ascii=False), now_iso()),
        )

    def _append_ledger(
        self,
        conn: sqlite3.Connection,
        event_type: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        created_at = now_iso()
        cur = conn.execute(
            "INSERT INTO ledger(event_type, payload, created_at) VALUES (?, ?, ?)",
            (event_type, json.dumps(payload, ensure_ascii=False, sort_keys=True), created_at),
        )
        seq = cur.lastrowid
        event_id = f"{self.room_id}:L{seq:08d}"
        conn.execute("UPDATE ledger SET event_id = ? WHERE seq = ?", (event_id, seq))
        event = {
            "event_id": event_id,
            "event_seq": seq,
            "event_type": event_type,
            "payload": payload,
            "created_at": created_at,
        }
        return event

    # ------------------------------------------------------------- issue

    def issue_paper(
        self,
        *,
        caller_ref: str,
        student_id: str,
        issue_no: str,
        roll_no: str,
    ) -> dict[str, Any]:
        """Hand out one paper. All four rule checks share one transaction."""
        content = {"student_id": student_id, "issue_no": issue_no, "roll_no": roll_no}
        with self._lock, self._tx() as conn:
            replay = self._idempotency_lookup(conn, caller_ref, OP_ISSUE, content)
            if replay is not None:
                return replay

            student = conn.execute(
                "SELECT * FROM roster WHERE student_id = ?", (student_id,)
            ).fetchone()
            if student is None:
                raise UnknownStudent(
                    f"student {student_id!r} is not entrusted to room {self.room_id!r}"
                )
            if student["custody"] != "HELD":
                raise NotCustodian(
                    f"room {self.room_id!r} no longer holds student {student_id!r} "
                    f"(handoff {student['latest_handoff_id']})"
                )
            if student["issued_roll_no"] is not None:
                raise StudentAlreadyIssued(
                    f"student {student_id!r} already received roll {student['issued_roll_no']}"
                )
            if student["issue_no"] != issue_no:
                raise IssueMismatch(
                    f"student {student_id!r} is registered for issue {student['issue_no']!r}, "
                    f"not {issue_no!r}"
                )

            roll = conn.execute("SELECT * FROM rolls WHERE roll_no = ?", (roll_no,)).fetchone()
            if roll is None:
                raise UnknownRoll(
                    f"roll {roll_no!r} is not held by room {self.room_id!r}"
                )
            if roll["status"] != "HELD":
                raise RollAlreadyIssued(f"roll {roll_no!r} was already issued")
            if roll["issue_no"] != issue_no:
                raise IssueMismatch(
                    f"roll {roll_no!r} carries issue {roll['issue_no']!r}, not {issue_no!r}"
                )

            now = now_iso()
            conn.execute(
                "UPDATE rolls SET status='ISSUED', issued_to=?, updated_at=? WHERE roll_no=?",
                (student_id, now, roll_no),
            )
            conn.execute(
                "UPDATE roster SET issued_roll_no=?, updated_at=? WHERE student_id=?",
                (roll_no, now, student_id),
            )
            payload = {
                "room_id": self.room_id,
                "exam_id": self.exam_id,
                "student_id": student_id,
                "issue_no": issue_no,
                "roll_no": roll_no,
                "caller_ref": caller_ref,
            }
            event = self._append_ledger(conn, EVENT_ISSUED, payload)
            result = {
                "status": "ISSUED",
                "event_id": event["event_id"],
                "room_id": self.room_id,
                "student_id": student_id,
                "issue_no": issue_no,
                "roll_no": roll_no,
                "issued_at": event["created_at"],
                "replayed": False,
            }
            self._store_idempotency(conn, caller_ref, OP_ISSUE, content, result)
            return dict(result)

    # ------------------------------------------------------- transfer out

    def transfer_out(
        self,
        *,
        caller_ref: str,
        student_id: str,
        to_room: str,
    ) -> dict[str, Any]:
        """Give custody of an un-issued student to another room; stop issuing here."""
        content = {"student_id": student_id, "to_room": to_room}
        with self._lock, self._tx() as conn:
            replay = self._idempotency_lookup(conn, caller_ref, OP_TRANSFER_OUT, content)
            if replay is not None:
                return replay

            if to_room == self.room_id:
                raise RuleViolation("a handoff must target a different room")
            student = conn.execute(
                "SELECT * FROM roster WHERE student_id = ?", (student_id,)
            ).fetchone()
            if student is None:
                raise UnknownStudent(
                    f"student {student_id!r} is not entrusted to room {self.room_id!r}"
                )
            if student["custody"] != "HELD":
                raise NotCustodian(
                    f"room {self.room_id!r} already handed student {student_id!r} away"
                )
            if student["issued_roll_no"] is not None:
                raise StudentAlreadyIssued(
                    f"student {student_id!r} already received a paper; issued students cannot move"
                )

            seq = int(student["latest_seq"]) + 1
            handoff_id = new_id("HO")
            envelope = HandoffEnvelope.mint(
                handoff_id=handoff_id,
                exam_id=self.exam_id,
                seq=seq,
                student_id=student_id,
                issue_no=student["issue_no"],
                from_room=self.room_id,
                to_room=to_room,
                previous_handoff_id=student["latest_handoff_id"],
                secret=self.meta["secret"],
            )
            file_path = self.outbox_dir / f"{handoff_id}.json"
            write_envelope(file_path, envelope)

            now = now_iso()
            conn.execute(
                """
                UPDATE roster
                   SET custody='AWAY', latest_handoff_id=?, latest_seq=?, updated_at=?
                 WHERE student_id=?
                """,
                (handoff_id, seq, now, student_id),
            )
            conn.execute(
                """
                INSERT INTO handoffs_out(handoff_id, seq, student_id, to_room, file_path, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (handoff_id, seq, student_id, to_room, str(file_path), now),
            )
            payload = {
                "room_id": self.room_id,
                "exam_id": self.exam_id,
                "student_id": student_id,
                "issue_no": student["issue_no"],
                "to_room": to_room,
                "handoff_id": handoff_id,
                "handoff_seq": seq,
                "previous_handoff_id": student["latest_handoff_id"],
                "caller_ref": caller_ref,
            }
            event = self._append_ledger(conn, EVENT_TRANSFERRED, payload)
            result = {
                "status": "TRANSFERRED",
                "event_id": event["event_id"],
                "handoff_id": handoff_id,
                "handoff_seq": seq,
                "student_id": student_id,
                "issue_no": student["issue_no"],
                "from_room": self.room_id,
                "to_room": to_room,
                "previous_handoff_id": student["latest_handoff_id"],
                "file_path": str(file_path),
                "transferred_at": event["created_at"],
                "replayed": False,
            }
            self._store_idempotency(conn, caller_ref, OP_TRANSFER_OUT, content, result)
            return dict(result)

    def get_handoff_file(self, handoff_id: str) -> Path:
        """Re-fetch a previously produced handoff file after a lost reply."""
        row = self._conn.execute(
            "SELECT file_path FROM handoffs_out WHERE handoff_id = ?", (handoff_id,)
        ).fetchone()
        if row is None:
            raise HandoffRejected(f"unknown handoff {handoff_id!r}")
        path = Path(row["file_path"])
        if not path.exists():
            # Reconstruct the durable envelope from the ledger record.
            event = self._conn.execute(
                "SELECT payload FROM ledger WHERE event_type=? AND json_extract(payload, '$.handoff_id')=?",
                (EVENT_TRANSFERRED, handoff_id),
            ).fetchone()
            if event is None:
                raise HandoffRejected(f"handoff {handoff_id!r} has no durable record")
            payload = json.loads(event["payload"])
            student = self._conn.execute(
                "SELECT * FROM roster WHERE student_id=?", (payload["student_id"],)
            ).fetchone()
            envelope = HandoffEnvelope.mint(
                handoff_id=handoff_id,
                exam_id=self.exam_id,
                seq=payload["handoff_seq"],
                student_id=payload["student_id"],
                issue_no=payload["issue_no"],
                from_room=payload["room_id"],
                to_room=payload["to_room"],
                previous_handoff_id=payload["previous_handoff_id"],
                secret=self.meta["secret"],
            )
            write_envelope(path, envelope)
        return path

    # -------------------------------------------------------- receive

    def receive_handoff(
        self,
        *,
        caller_ref: str,
        envelope_path: Path | str,
    ) -> dict[str, Any]:
        """Accept an incoming envelope; reject stale chains and replays."""
        envelope_path = Path(envelope_path)
        envelope = read_envelope(envelope_path)
        envelope.verify(secret=self.meta["secret"], expected_exam_id=self.exam_id)
        content = {"handoff_id": envelope.handoff_id}

        with self._lock, self._tx() as conn:
            replay = self._idempotency_lookup(conn, caller_ref, OP_RECEIVE, content)
            if replay is not None:
                return replay

            if envelope.to_room != self.room_id:
                raise HandoffRejected(
                    f"handoff {envelope.handoff_id} targets room {envelope.to_room!r}, "
                    f"not {self.room_id!r}"
                )

            existing = conn.execute(
                "SELECT handoff_id FROM handoffs_in WHERE handoff_id = ?",
                (envelope.handoff_id,),
            ).fetchone()
            if existing is not None:
                raise HandoffRejected(
                    f"handoff {envelope.handoff_id} was already received; re-delivery cannot "
                    "change custody"
                )

            student = conn.execute(
                "SELECT * FROM roster WHERE student_id = ?", (envelope.student_id,)
            ).fetchone()
            if student is not None:
                expected_prev = student["latest_handoff_id"]
                if envelope.previous_handoff_id != expected_prev:
                    raise HandoffRejected(
                        f"stale handoff for {envelope.student_id}: previous_handoff_id="
                        f"{envelope.previous_handoff_id!r} but local chain head is "
                        f"{expected_prev!r}; old files cannot restore eligibility"
                    )
                if student["issued_roll_no"] is not None:
                    raise StudentAlreadyIssued(
                        f"student {envelope.student_id} already holds a paper here"
                    )
                if student["issue_no"] != envelope.issue_no:
                    raise IssueMismatch(
                        f"handoff issue {envelope.issue_no!r} does not match registered "
                        f"issue {student['issue_no']!r}"
                    )

            # Durably keep the received file inside this room's own storage.
            stored_path = self.inbox_dir / f"{envelope.handoff_id}.json"
            write_envelope(stored_path, envelope)

            now = now_iso()
            if student is None:
                # First time this room sees the student.
                conn.execute(
                    """
                    INSERT INTO roster
                        (student_id, issue_no, initial_room, custody,
                         latest_handoff_id, latest_seq, updated_at)
                    VALUES (?, ?, ?, 'HELD', ?, ?, ?)
                    """,
                    (
                        envelope.student_id,
                        envelope.issue_no,
                        envelope.from_room,
                        envelope.handoff_id,
                        envelope.seq,
                        now,
                    ),
                )
            else:
                # The room may be re-receiving a student it previously gave away.
                conn.execute(
                    """
                    UPDATE roster
                       SET custody='HELD', latest_handoff_id=?, latest_seq=?, updated_at=?
                     WHERE student_id=?
                    """,
                    (envelope.handoff_id, envelope.seq, now, envelope.student_id),
                )
            conn.execute(
                """
                INSERT INTO handoffs_in(handoff_id, student_id, from_room, seq, file_path, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    envelope.handoff_id,
                    envelope.student_id,
                    envelope.from_room,
                    envelope.seq,
                    str(stored_path),
                    now,
                ),
            )
            payload = {
                "room_id": self.room_id,
                "exam_id": self.exam_id,
                "student_id": envelope.student_id,
                "issue_no": envelope.issue_no,
                "from_room": envelope.from_room,
                "handoff_id": envelope.handoff_id,
                "handoff_seq": envelope.seq,
                "previous_handoff_id": envelope.previous_handoff_id,
                "caller_ref": caller_ref,
            }
            event = self._append_ledger(conn, EVENT_RECEIVED, payload)
            result = {
                "status": "RECEIVED",
                "event_id": event["event_id"],
                "handoff_id": envelope.handoff_id,
                "handoff_seq": envelope.seq,
                "student_id": envelope.student_id,
                "issue_no": envelope.issue_no,
                "from_room": envelope.from_room,
                "room_id": self.room_id,
                "file_path": str(stored_path),
                "received_at": event["created_at"],
                "replayed": False,
            }
            self._store_idempotency(conn, caller_ref, OP_RECEIVE, content, result)
            return dict(result)

    # ------------------------------------------------------------ views

    def student_view(self, student_id: str) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT * FROM roster WHERE student_id = ?", (student_id,)
        ).fetchone()
        if row is None:
            raise UnknownStudent(
                f"student {student_id!r} is unknown to room {self.room_id!r}"
            )
        return dict(row)

    def roll_view(self, roll_no: str) -> dict[str, Any]:
        row = self._conn.execute("SELECT * FROM rolls WHERE roll_no = ?", (roll_no,)).fetchone()
        if row is None:
            raise UnknownRoll(f"roll {roll_no!r} is unknown to room {self.room_id!r}")
        return dict(row)

    def list_students(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM roster ORDER BY student_id").fetchall()
        return [dict(row) for row in rows]

    def list_rolls(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM rolls ORDER BY roll_no").fetchall()
        return [dict(row) for row in rows]

    def ledger_events(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT event_id, event_type, payload, created_at FROM ledger ORDER BY seq"
        ).fetchall()
        return [
            {
                "event_id": row["event_id"],
                "event_type": row["event_type"],
                "payload": json.loads(row["payload"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def status(self) -> dict[str, Any]:
        counts = {
            "students_held": self._conn.execute(
                "SELECT COUNT(*) c FROM roster WHERE custody='HELD'"
            ).fetchone()["c"],
            "students_away": self._conn.execute(
                "SELECT COUNT(*) c FROM roster WHERE custody='AWAY'"
            ).fetchone()["c"],
            "students_issued": self._conn.execute(
                "SELECT COUNT(*) c FROM roster WHERE issued_roll_no IS NOT NULL"
            ).fetchone()["c"],
            "rolls_held": self._conn.execute(
                "SELECT COUNT(*) c FROM rolls WHERE status='HELD'"
            ).fetchone()["c"],
            "rolls_issued": self._conn.execute(
                "SELECT COUNT(*) c FROM rolls WHERE status='ISSUED'"
            ).fetchone()["c"],
            "ledger_events": self._conn.execute("SELECT COUNT(*) c FROM ledger").fetchone()["c"],
        }
        return {
            "room_id": self.room_id,
            "exam_id": self.exam_id,
            "db_path": str(self.db_path),
            "counts": counts,
        }

    # ----------------------------------------------------- upload bundle

    def export_bundle(self) -> Path:
        """Write the room's independent ledger upload as a signed JSON bundle."""
        from .handoff import payload_checksum, payload_hmac

        base = {
            "kind": "carto-room-ledger-bundle/v1",
            "room_id": self.room_id,
            "exam_id": self.exam_id,
            "exported_at": now_iso(),
            "events": self.ledger_events(),
        }
        bundle = dict(base)
        bundle["checksum"] = payload_checksum(base)
        bundle["hmac"] = payload_hmac(bundle, self.meta["secret"])
        path = self.bundle_dir / f"ledger-{bundle['exported_at'].replace(':', '-')}.json"
        atomic_write_json(path, bundle)
        return path
