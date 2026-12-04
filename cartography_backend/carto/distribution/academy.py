"""Academic-affairs reconciliation node for offline paper distribution.

The academic node never sees room databases.  It provisions rooms from its
registration data and later receives two kinds of signed files:

* room ledger bundles (each room independently uploads its own append log);
* nothing else is required: handoff envelopes are embedded inside the ledger
  TRANSFERRED/RECEIVED events, so bundles can arrive in any order.

Bundles may be retransmitted and may overtake each other.  Ingestion is
idempotent on ``(room_id, event_id)``.  After every ingest the affected
students are reconciled:

* an issuance whose custody basis is not fully present yet is shown as
  ``PENDING_REVIEW`` (待核);
* once the complete handoff chain has arrived and every check passes, it
  becomes ``CONFIRMED`` with student, roll, print issue, issuing room and the
  full handoff path;
* hard violations (double issuance, reused roll, wrong room inventory, wrong
  issue, broken custody chain) become permanent anomalies;
* retransmission or a different arrival order can never create a second
  issuance or mutate an already confirmed result;
* students with no issuance event at all read as ``NO_RECORD`` (未收到发卷记录).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from ..model import canonical_json, now_iso
from .errors import AlreadyProvisioned, BundleRejected, NotProvisioned
from .handoff import (
    EVENT_ISSUED,
    EVENT_RECEIVED,
    EVENT_TRANSFERRED,
    payload_checksum,
    payload_hmac,
)

# Student issuance states.
STATE_PENDING = "PENDING_REVIEW"
STATE_CONFIRMED = "CONFIRMED"
STATE_ANOMALY = "ANOMALY"
STATE_NO_RECORD = "NO_RECORD"

# Handoff chain-link states.
HO_RECEIPTED = "RECEIPTED"        # only TRANSFERRED seen (file left old room)
HO_RECEIVED_ONLY = "RECEIVED_ONLY"  # only RECEIVED seen (arrived early)
HO_COMPLETE = "COMPLETE"          # both sides present

# Anomaly codes.
ANOM_DOUBLE_STUDENT = "DUPLICATE_ISSUE_STUDENT"
ANOM_ROLL_REUSED = "ROLL_ALREADY_ISSUED_ELSEWHERE"
ANOM_ROOM_INVENTORY = "ROLL_NOT_REGISTERED_TO_ROOM"
ANOM_ISSUE_MISMATCH = "ISSUE_NUMBER_MISMATCH"
ANOM_STUDENT_UNKNOWN = "STUDENT_NOT_REGISTERED"
ANOM_CUSTODY_CONFLICT = "CUSTODY_CONFLICT"
ANOM_BAD_CHAIN = "HANDOFF_CHAIN_BROKEN"
ANOM_UNVERIFIABLE = "UNVERIFIABLE_ISSUANCE"

ANOMALY_LABELS = {
    ANOM_DOUBLE_STUDENT: "同一学生出现第二次发卷",
    ANOM_ROLL_REUSED: "同一卷号被第二次发出",
    ANOM_ROOM_INVENTORY: "发卷考场没有该卷号的库存登记",
    ANOM_ISSUE_MISMATCH: "印发号与登记不符",
    ANOM_STUDENT_UNKNOWN: "学生未在本场考试登记",
    ANOM_CUSTODY_CONFLICT: "发卷时本考场不负责该学生（换场链冲突）",
    ANOM_BAD_CHAIN: "换场交接链断裂或前后不一致",
    ANOM_UNVERIFIABLE: "交接依据长期缺失，无法核实",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS students (
    student_id TEXT PRIMARY KEY,
    issue_no TEXT NOT NULL,
    initial_room TEXT NOT NULL,
    map_edition_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS map_issues (
    issue_no TEXT PRIMARY KEY,
    map_edition_id TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS rolls (
    roll_no TEXT PRIMARY KEY,
    issue_no TEXT NOT NULL,
    room_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rooms (
    room_id TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS events (
    event_uid TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    UNIQUE(room_id, event_id)
);
CREATE TABLE IF NOT EXISTS handoffs (
    handoff_id TEXT PRIMARY KEY,
    exam_id TEXT,
    seq INTEGER NOT NULL,
    student_id TEXT NOT NULL,
    issue_no TEXT,
    from_room TEXT,
    to_room TEXT,
    previous_handoff_id TEXT,
    status TEXT NOT NULL,
    transferred_event_uid TEXT,
    received_event_uid TEXT,
    first_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS issuance_state (
    student_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    winning_event_uid TEXT,
    room_id TEXT,
    roll_no TEXT,
    issue_no TEXT,
    handoff_path_json TEXT,
    map_edition_id TEXT,
    reason TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS anomalies (
    anomaly_uid TEXT PRIMARY KEY,
    code TEXT NOT NULL,
    student_id TEXT,
    roll_no TEXT,
    room_id TEXT,
    event_uid TEXT,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS grading_questions (
    question_no TEXT PRIMARY KEY,
    full_score INTEGER NOT NULL,
    ordinal INTEGER NOT NULL,
    registered_at TEXT NOT NULL
);
"""


class Academy:
    """Academic-affairs node with its own durable database."""

    def __init__(self, academy_dir: Path | str) -> None:
        self.academy_dir = Path(academy_dir)
        self.db_path = self.academy_dir / "academy.db"
        self.bundle_inbox = self.academy_dir / "bundle-inbox"
        self._lock = threading.RLock()
        self._conn = self._connect()
        self._load_meta()

    # ---------------------------------------------------------------- setup

    @classmethod
    def provision(
        cls,
        base_dir: Path | str,
        *,
        exam_id: str,
        secret: str,
        students: list[dict[str, str]],
        rolls: list[dict[str, str]],
        map_issues: list[dict[str, str]] | None = None,
    ) -> "Academy":
        academy_dir = Path(base_dir) / "academy"
        db_path = academy_dir / "academy.db"
        if db_path.exists():
            raise AlreadyProvisioned(f"academy node already provisioned at {academy_dir}")
        academy_dir.mkdir(parents=True, exist_ok=True)
        (academy_dir / "bundle-inbox").mkdir(parents=True, exist_ok=True)
        node = cls(academy_dir)
        try:
            with node._tx() as conn:
                conn.executemany(
                    "INSERT INTO meta(key, value) VALUES (?, ?)",
                    [
                        ("exam_id", exam_id),
                        ("secret", secret),
                        ("provisioned_at", now_iso()),
                    ],
                )
                now = now_iso()
                conn.executemany(
                    "INSERT OR IGNORE INTO rooms(room_id) VALUES (?)",
                    [(r,) for r in {item["room_id"] for item in rolls}
                     ]
                    + [(s,) for s in {item["initial_room"] for item in students}],
                )
                conn.executemany(
                    """
                    INSERT INTO students(student_id, issue_no, initial_room, map_edition_id)
                    VALUES (:student_id, :issue_no, :initial_room, :map_edition_id)
                    """,
                    [
                        {
                            "student_id": item["student_id"],
                            "issue_no": item["issue_no"],
                            "initial_room": item["initial_room"],
                            "map_edition_id": item["map_edition_id"],
                        }
                        for item in students
                    ],
                )
                conn.executemany(
                    "INSERT INTO rolls(roll_no, issue_no, room_id) VALUES (:roll_no, :issue_no, :room_id)",
                    [
                        {
                            "roll_no": item["roll_no"],
                            "issue_no": item["issue_no"],
                            "room_id": item["room_id"],
                        }
                        for item in rolls
                    ],
                )
                for issue in map_issues or []:
                    conn.execute(
                        "INSERT OR REPLACE INTO map_issues(issue_no, map_edition_id, note) VALUES (?, ?, ?)",
                        (issue["issue_no"], issue["map_edition_id"], issue.get("note", "")),
                    )
            node._load_meta()
            return node
        except BaseException:
            node.close()
            raise

    @classmethod
    def open(cls, academy_dir: Path | str) -> "Academy":
        node = cls(academy_dir)
        if not node.meta:
            node.close()
            raise NotProvisioned(f"no provisioned academy database at {academy_dir}")
        return node

    def _connect(self) -> sqlite3.Connection:
        self.academy_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            self.db_path,
            timeout=30,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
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
    def exam_id(self) -> str:
        return self.meta.get("exam_id", "")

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

    def _tx(self) -> "Academy._Tx":
        return Academy._Tx(self._conn)

    # ----------------------------------------------------- registration

    def register_map_edition(self, issue_no: str, map_edition_id: str, note: str = "") -> None:
        """Later map corrections get a new edition; old print issues stay pinned."""
        with self._lock, self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO map_issues(issue_no, map_edition_id, note) VALUES (?, ?, ?)",
                (issue_no, map_edition_id, note),
            )

    # ------------------------------------------------------------- ingest

    def ingest_bundle_file(self, path: Path | str) -> dict[str, Any]:
        path = Path(path)
        try:
            with path.open("r", encoding="utf-8") as handle:
                bundle = json.load(handle)
        except FileNotFoundError as exc:
            raise BundleRejected(f"bundle not found: {path}") from exc
        except json.JSONDecodeError as exc:
            raise BundleRejected(f"bundle {path} is not valid JSON: {exc}") from exc
        return self.ingest_bundle(bundle)

    def ingest_bundle(self, bundle: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(bundle, dict) or bundle.get("kind") != "carto-room-ledger-bundle/v1":
            raise BundleRejected("not a carto-room-ledger-bundle/v1 document")
        room_id = bundle.get("room_id")
        exam_id = bundle.get("exam_id")
        events = bundle.get("events")
        if not room_id or not isinstance(events, list):
            raise BundleRejected("bundle requires room_id and events[]")
        if exam_id != self.exam_id:
            raise BundleRejected(
                f"bundle exam {exam_id!r} does not match academy exam {self.exam_id!r}"
            )
        base = {k: v for k, v in bundle.items() if k not in {"checksum", "hmac"}}
        checksum = bundle.get("checksum")
        if not checksum or checksum != payload_checksum(base):
            raise BundleRejected(f"bundle from {room_id}: checksum mismatch (corrupt file)")
        expected_hmac = payload_hmac({**base, "checksum": checksum}, self.meta["secret"])
        import hmac as _hmac

        if not _hmac.compare_digest(expected_hmac, bundle.get("hmac", "")):
            raise BundleRejected(f"bundle from {room_id}: invalid HMAC (forged file)")

        affected: set[str] = set()
        inserted = 0
        duplicates = 0
        with self._lock, self._tx() as conn:
            room_known = conn.execute(
                "SELECT 1 FROM rooms WHERE room_id=?", (room_id,)
            ).fetchone()
            if room_known is None:
                raise BundleRejected(f"room {room_id!r} is not registered for this exam")
            now = now_iso()
            for event in events:
                self._validate_event_shape(event)
                event_uid = f"{room_id}:{event['event_id']}"
                existing = conn.execute(
                    "SELECT 1 FROM events WHERE event_uid=?", (event_uid,)
                ).fetchone()
                if existing is not None:
                    # Retransmission: ignore, never mutate.
                    duplicates += 1
                    payload = event["payload"]
                    if payload.get("student_id"):
                        affected.add(payload["student_id"])
                    continue
                conn.execute(
                    """
                    INSERT INTO events
                        (event_uid, room_id, event_id, event_type, payload, created_at, ingested_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_uid,
                        room_id,
                        event["event_id"],
                        event["event_type"],
                        json.dumps(event["payload"], ensure_ascii=False, sort_keys=True),
                        event["created_at"],
                        now,
                    ),
                )
                inserted += 1
                self._index_handoff_event(conn, event_uid, room_id, event, now)
                payload = event["payload"]
                if payload.get("student_id"):
                    affected.add(payload["student_id"])

            # Every student touched by any event must be reconciled, including
            # students referenced by forged/duplicate payloads that were already
            # known under another event uid.  Each student is reconciled exactly
            # once per ingest so derived anomalies are not deleted and re-added
            # within the same transaction.
            to_reconcile = set(affected)
            self._reconcile_roll_reuse(conn)
            # Roll reuse may attach evidence to a student not in this batch;
            # reconcile them once as well so anomaly visibility stays consistent.
            for row in conn.execute(
                "SELECT DISTINCT student_id FROM anomalies "
                "WHERE code = ? AND student_id IS NOT NULL",
                (ANOM_ROLL_REUSED,),
            ).fetchall():
                to_reconcile.add(row["student_id"])
            for student_id in sorted(to_reconcile):
                self._reconcile_student(conn, student_id)

        return {
            "room_id": room_id,
            "events_in_bundle": len(events),
            "events_inserted": inserted,
            "events_duplicate": duplicates,
            "students_reconciled": sorted(affected),
        }

    @staticmethod
    def _validate_event_shape(event: Any) -> None:
        if not isinstance(event, dict):
            raise BundleRejected("each ledger event must be an object")
        for field in ("event_id", "event_type", "payload", "created_at"):
            if field not in event:
                raise BundleRejected(f"ledger event missing {field!r}")
        if event["event_type"] not in {EVENT_ISSUED, EVENT_TRANSFERRED, EVENT_RECEIVED}:
            raise BundleRejected(f"unknown event type {event['event_type']!r}")
        if not isinstance(event["payload"], dict):
            raise BundleRejected("ledger event payload must be an object")

    def _index_handoff_event(
        self,
        conn: sqlite3.Connection,
        event_uid: str,
        room_id: str,
        event: dict[str, Any],
        now: str,
    ) -> None:
        etype = event["event_type"]
        payload = event["payload"]
        if etype == EVENT_ISSUED:
            return
        hid = payload.get("handoff_id")
        if not hid:
            raise BundleRejected(f"{etype} event without handoff_id")
        row = conn.execute("SELECT * FROM handoffs WHERE handoff_id=?", (hid,)).fetchone()
        if row is None:
            conn.execute(
                """
                INSERT INTO handoffs
                    (handoff_id, exam_id, seq, student_id, issue_no, from_room, to_room,
                     previous_handoff_id, status, transferred_event_uid,
                     received_event_uid, first_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    hid,
                    payload.get("exam_id"),
                    int(payload.get("handoff_seq", 0)),
                    payload["student_id"],
                    payload.get("issue_no"),
                    payload.get("room_id") if etype == EVENT_TRANSFERRED else payload.get("from_room"),
                    payload.get("to_room") if etype == EVENT_TRANSFERRED else room_id,
                    payload.get("previous_handoff_id"),
                    HO_RECEIPTED if etype == EVENT_TRANSFERRED else HO_RECEIVED_ONLY,
                    event_uid if etype == EVENT_TRANSFERRED else None,
                    event_uid if etype == EVENT_RECEIVED else None,
                    now,
                ),
            )
            return

        # The other side of an already-known handoff has now arrived.
        updates: dict[str, Any] = {}
        if etype == EVENT_TRANSFERRED:
            updates["transferred_event_uid"] = event_uid
            if row["from_room"] is None:
                updates["from_room"] = payload.get("room_id")
            if row["to_room"] is None:
                updates["to_room"] = payload.get("to_room")
        else:
            updates["received_event_uid"] = event_uid
            if row["to_room"] is None:
                updates["to_room"] = room_id
        if row["issue_no"] is None and payload.get("issue_no"):
            updates["issue_no"] = payload["issue_no"]
        if row["previous_handoff_id"] is None and payload.get("previous_handoff_id") is not None:
            updates["previous_handoff_id"] = payload["previous_handoff_id"]

        has_both = (
            (updates.get("transferred_event_uid") or row["transferred_event_uid"]) is not None
            and (updates.get("received_event_uid") or row["received_event_uid"]) is not None
        )
        if has_both:
            updates["status"] = HO_COMPLETE
        sets = ", ".join(f"{key}=?" for key in updates)
        values = list(updates.values()) + [hid]
        conn.execute(f"UPDATE handoffs SET {sets} WHERE handoff_id=?", values)

    # ----------------------------------------------------- reconciliation

    def _add_anomaly(
        self,
        conn: sqlite3.Connection,
        *,
        code: str,
        student_id: str | None,
        roll_no: str | None,
        room_id: str | None,
        event_uid: str | None,
        detail: str,
    ) -> str:
        import hashlib

        anomaly_uid = "ANOM_" + hashlib.sha256(
            canonical_json(
                {
                    "code": code,
                    "student_id": student_id,
                    "roll_no": roll_no,
                    "room_id": room_id,
                    "event_uid": event_uid,
                    "detail": detail,
                }
            ).encode("utf-8")
        ).hexdigest()[:16]
        conn.execute(
            """
            INSERT OR IGNORE INTO anomalies
                (anomaly_uid, code, student_id, roll_no, room_id, event_uid, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (anomaly_uid, code, student_id, roll_no, room_id, event_uid, detail, now_iso()),
        )
        return anomaly_uid

    def _detect_late_duplicates(
        self,
        conn: sqlite3.Connection,
        student_id: str,
        confirmed: sqlite3.Row,
    ) -> None:
        """Record any issuance beyond the frozen winning event as a double issue.

        The confirmed row is never modified; this only appends anomaly evidence
        for events arriving after confirmation.  Insertion is idempotent.
        """
        winning_uid = confirmed["winning_event_uid"]
        extras = conn.execute(
            """
            SELECT * FROM events
             WHERE event_type = ?
               AND json_extract(payload, '$.student_id') = ?
               AND event_uid != ?
             ORDER BY room_id, event_id
            """,
            (EVENT_ISSUED, student_id, winning_uid),
        ).fetchall()
        for extra in extras:
            payload = json.loads(extra["payload"])
            self._add_anomaly(
                conn,
                code=ANOM_DOUBLE_STUDENT,
                student_id=student_id,
                roll_no=payload.get("roll_no"),
                room_id=extra["room_id"],
                event_uid=extra["event_uid"],
                detail=(
                    f"学生 {student_id} 的发卷已确认（{confirmed['roll_no']}），"
                    f"又出现发卷 {payload.get('roll_no')}（考场 {extra['room_id']}）；"
                    "已确认结果不变，第二次发卷记为异常"
                ),
            )
            # A confirmed student being issued by a room that never held them
            # is also a custody conflict worth surfacing.
            chain, _, _ = self._build_chain(conn, student_id)
            custodian, basis_complete, _ = self._custody_at_issuance(
                conn, student_id, confirmed["room_id"], chain, extra
            )
            if basis_complete and custodian != extra["room_id"]:
                self._add_anomaly(
                    conn,
                    code=ANOM_CUSTODY_CONFLICT,
                    student_id=student_id,
                    roll_no=payload.get("roll_no"),
                    room_id=extra["room_id"],
                    event_uid=extra["event_uid"],
                    detail=(
                        f"已确认学生 {student_id} 又被 {extra['room_id']} 发卷，"
                        f"该考场并不负责此学生（负责方 {custodian}）"
                    ),
                )

    def _reconcile_roll_reuse(self, conn: sqlite3.Connection) -> None:
        """A roll number globally can only be issued once.

        This is a permanent, cross-student anomaly: it is never cleared by
        per-student reconciliation recomputation.
        """
        rows = conn.execute(
            """
            SELECT roll AS roll_no, student_id, room_id, event_uid FROM (
                SELECT json_extract(payload, '$.roll_no') AS roll,
                       json_extract(payload, '$.student_id') AS student_id,
                       room_id, event_uid,
                       ROW_NUMBER() OVER (
                           PARTITION BY json_extract(payload, '$.roll_no')
                           ORDER BY room_id, event_id
                       ) AS rn
                  FROM events
                 WHERE event_type = ?
            ) WHERE rn > 1
            """,
            (EVENT_ISSUED,),
        ).fetchall()
        for row in rows:
            self._add_anomaly(
                conn,
                code=ANOM_ROLL_REUSED,
                student_id=row["student_id"],
                roll_no=row["roll_no"],
                room_id=row["room_id"],
                event_uid=row["event_uid"],
                detail=f"卷号 {row['roll_no']} 在多条发卷事件中出现，全局只能发一次",
            )

    def _reconcile_student(self, conn: sqlite3.Connection, student_id: str) -> None:
        # Confirmed results are frozen: retransmissions/reordering can never
        # change the winning issuance.  A *later* duplicate issuance is still
        # hard evidence of a double-issue attempt and must be recorded as an
        # anomaly even though the confirmed result itself stays untouched.
        prior = conn.execute(
            "SELECT * FROM issuance_state WHERE student_id=?", (student_id,)
        ).fetchone()
        if prior is not None and prior["state"] == STATE_CONFIRMED:
            self._detect_late_duplicates(conn, student_id, prior)
            return

        # Recomputable soft state: drop prior pending/anomaly state for this
        # student plus the per-student derived anomalies, while keeping the
        # permanent global roll-reuse anomalies produced by
        # _reconcile_roll_reuse().  Reconciliation therefore stays deterministic
        # and idempotent without losing global hard evidence.
        conn.execute("DELETE FROM issuance_state WHERE student_id=?", (student_id,))
        conn.execute(
            "DELETE FROM anomalies WHERE student_id=? AND code != ?",
            (student_id, ANOM_ROLL_REUSED),
        )

        registered = conn.execute(
            "SELECT * FROM students WHERE student_id=?", (student_id,)
        ).fetchone()
        if registered is None:
            issuances = conn.execute(
                "SELECT * FROM events WHERE event_type=? AND json_extract(payload, '$.student_id')=?",
                (EVENT_ISSUED, student_id),
            ).fetchall()
            for event in issuances:
                payload = json.loads(event["payload"])
                self._add_anomaly(
                    conn,
                    code=ANOM_STUDENT_UNKNOWN,
                    student_id=student_id,
                    roll_no=payload.get("roll_no"),
                    room_id=event["room_id"],
                    event_uid=event["event_uid"],
                    detail=f"学生 {student_id} 未在本场考试登记",
                )
            if issuances:
                self._upsert_state(
                    conn,
                    student_id,
                    STATE_ANOMALY,
                    reason="学生未登记",
                )
            return

        # All issuance events for the student, in the durable ledger order.
        # Room ledger event ids are "<room>:L<zero-padded seq>", so lexical
        # ordering matches numeric ledger order; created_at may be identical for
        # forged/replayed payloads and must not be the ordering key.
        issuances = conn.execute(
            """
            SELECT * FROM events
             WHERE event_type = ?
               AND json_extract(payload, '$.student_id') = ?
             ORDER BY room_id, event_id
            """,
            (EVENT_ISSUED, student_id),
        ).fetchall()

        if not issuances:
            # No issuance record at all: 未收到发卷记录.
            self._upsert_state(
                conn,
                student_id,
                STATE_NO_RECORD,
                issue_no=registered["issue_no"],
                map_edition_id=registered["map_edition_id"],
                reason="尚无发卷记录",
            )
            return

        winner = issuances[0]
        winner_payload = json.loads(winner["payload"])

        # Every extra issuance is independently a student-level double issue,
        # even if it also reuses a roll (roll reuse is flagged separately and
        # globally).  None of them can become the confirmed result.
        for extra in issuances[1:]:
            extra_payload = json.loads(extra["payload"])
            self._add_anomaly(
                conn,
                code=ANOM_DOUBLE_STUDENT,
                student_id=student_id,
                roll_no=extra_payload.get("roll_no"),
                room_id=extra["room_id"],
                event_uid=extra["event_uid"],
                detail=(
                    f"学生 {student_id} 已有发卷 {winner_payload.get('roll_no')}，"
                    f"又出现发卷 {extra_payload.get('roll_no')}（考场 {extra['room_id']}）"
                ),
            )

        hard_errors: list[str] = []

        # Rule checks against the academic registration for every issuance.
        roll_seen: dict[str, str] = {}
        for issuance in issuances:
            payload = json.loads(issuance["payload"])
            roll_no = payload["roll_no"]
            if roll_no in roll_seen:
                self._add_anomaly(
                    conn,
                    code=ANOM_ROLL_REUSED,
                    student_id=student_id,
                    roll_no=roll_no,
                    room_id=issuance["room_id"],
                    event_uid=issuance["event_uid"],
                    detail=f"卷号 {roll_no} 被重复发出（先前事件 {roll_seen[roll_no]}）",
                )
            else:
                roll_seen[roll_no] = issuance["event_uid"]

            roll_row = conn.execute(
                "SELECT * FROM rolls WHERE roll_no=?", (roll_no,)
            ).fetchone()
            if roll_row is None:
                self._add_anomaly(
                    conn,
                    code=ANOM_ROOM_INVENTORY,
                    student_id=student_id,
                    roll_no=roll_no,
                    room_id=issuance["room_id"],
                    event_uid=issuance["event_uid"],
                    detail=f"卷号 {roll_no} 未登记于任何考场库存",
                )
            elif roll_row["room_id"] != issuance["room_id"]:
                self._add_anomaly(
                    conn,
                    code=ANOM_ROOM_INVENTORY,
                    student_id=student_id,
                    roll_no=roll_no,
                    room_id=issuance["room_id"],
                    event_uid=issuance["event_uid"],
                    detail=(
                        f"卷号 {roll_no} 登记在考场 {roll_row['room_id']}，"
                        f"却由 {issuance['room_id']} 发出"
                    ),
                )
            elif roll_row["issue_no"] != payload.get("issue_no"):
                self._add_anomaly(
                    conn,
                    code=ANOM_ISSUE_MISMATCH,
                    student_id=student_id,
                    roll_no=roll_no,
                    room_id=issuance["room_id"],
                    event_uid=issuance["event_uid"],
                    detail=(
                        f"卷号印发号 {roll_row['issue_no']} 与发卷事件印发号 "
                        f"{payload.get('issue_no')} 不符"
                    ),
                )

            if payload.get("issue_no") != registered["issue_no"]:
                self._add_anomaly(
                    conn,
                    code=ANOM_ISSUE_MISMATCH,
                    student_id=student_id,
                    roll_no=roll_no,
                    room_id=issuance["room_id"],
                    event_uid=issuance["event_uid"],
                    detail=(
                        f"学生登记印发号 {registered['issue_no']}，发卷事件为 "
                        f"{payload.get('issue_no')}"
                    ),
                )

        # Custody: walk the handoff chain as known so far.
        chain, chain_ok, chain_gap = self._build_chain(conn, student_id)
        if not chain_ok:
            hard_errors.append(
                self._add_anomaly(
                    conn,
                    code=ANOM_BAD_CHAIN,
                    student_id=student_id,
                    roll_no=winner_payload.get("roll_no"),
                    room_id=winner["room_id"],
                    event_uid=winner["event_uid"],
                    detail=chain_gap,
                )
            )

        custodian_room, basis_complete, path = self._custody_at_issuance(
            conn, student_id, registered["initial_room"], chain, winner
        )

        # Check custody for every issuing room; a room that never held the
        # student is a hard conflict regardless of roll reuse.
        for issuance in issuances:
            payload = json.loads(issuance["payload"])
            custodian_for_event, basis_for_event, _ = self._custody_at_issuance(
                conn, student_id, registered["initial_room"], chain, issuance
            )
            if not basis_for_event:
                continue
            if custodian_for_event != issuance["room_id"]:
                hard_errors.append(
                    self._add_anomaly(
                        conn,
                        code=ANOM_CUSTODY_CONFLICT,
                        student_id=student_id,
                        roll_no=payload.get("roll_no"),
                        room_id=issuance["room_id"],
                        event_uid=issuance["event_uid"],
                        detail=(
                            f"发卷考场 {issuance['room_id']} 在发卷时不负责该学生；"
                            f"负责考场应为 {custodian_for_event}"
                        ),
                    )
                )

        if len(issuances) > 1:
            # Multiple issuances can never confirm; surface as anomaly.
            hard_errors.append("multiple-issuances")

        if not basis_complete:
            # Missing handoff basis: 待核. It may confirm later when files arrive.
            self._upsert_state(
                conn,
                student_id,
                STATE_PENDING,
                event_uid=winner["event_uid"],
                room_id=winner["room_id"],
                roll_no=winner_payload["roll_no"],
                issue_no=winner_payload.get("issue_no"),
                handoff_path=path,
                map_edition_id=registered["map_edition_id"],
                reason="交接依据尚未到齐，待核",
            )
            return

        if hard_errors:
            self._upsert_state(
                conn,
                student_id,
                STATE_ANOMALY,
                event_uid=winner["event_uid"],
                room_id=winner["room_id"],
                roll_no=winner_payload["roll_no"],
                issue_no=winner_payload.get("issue_no"),
                handoff_path=path,
                map_edition_id=registered["map_edition_id"],
                reason="存在硬性违规，见异常清单",
            )
            return

        self._upsert_state(
            conn,
            student_id,
            STATE_CONFIRMED,
            event_uid=winner["event_uid"],
            room_id=winner["room_id"],
            roll_no=winner_payload["roll_no"],
            issue_no=winner_payload.get("issue_no"),
            handoff_path=path,
            map_edition_id=registered["map_edition_id"],
            reason="依据齐全，已确认",
        )

    def _build_chain(
        self, conn: sqlite3.Connection, student_id: str
    ) -> tuple[list[sqlite3.Row], bool, str]:
        """Return handoff rows in chain order and whether linkage is intact."""
        rows = conn.execute(
            "SELECT * FROM handoffs WHERE student_id=? ORDER BY seq, handoff_id",
            (student_id,),
        ).fetchall()
        previous = None
        ordered: list[sqlite3.Row] = []
        for row in rows:
            if row["previous_handoff_id"] != previous:
                return rows, False, (
                    f"交接链断裂：{row['handoff_id']} 的前驱 "
                    f"{row['previous_handoff_id']!r} 与链头 {previous!r} 不一致"
                )
            ordered.append(row)
            previous = row["handoff_id"]
        return ordered, True, ""

    def _custody_at_issuance(
        self,
        conn: sqlite3.Connection,
        student_id: str,
        initial_room: str,
        chain: list[sqlite3.Row],
        issuance_event: sqlite3.Row,
    ) -> tuple[str, bool, list[dict[str, Any]]]:
        """
        Determine who held the student when the issuance happened.

        A handoff only counts once both halves are present; an in-flight link
        (one half missing) makes the basis incomplete -> PENDING_REVIEW.
        """
        custodian = initial_room
        basis_complete = True
        path: list[dict[str, Any]] = []
        for link in chain:
            path.append(
                {
                    "handoff_id": link["handoff_id"],
                    "seq": link["seq"],
                    "from_room": link["from_room"],
                    "to_room": link["to_room"],
                    "status": link["status"],
                    "previous_handoff_id": link["previous_handoff_id"],
                }
            )
            if link["status"] != HO_COMPLETE:
                basis_complete = False
                continue
            # Compare event sequence within each room's ledger: the transfer-out
            # must have happened before the issuance if the issuer is the old room.
            if link["from_room"] == issuance_event["room_id"]:
                transferred = conn.execute(
                    "SELECT event_id FROM events WHERE event_uid=?",
                    (link["transferred_event_uid"],),
                ).fetchone()
                if transferred is not None and transferred["event_id"] > issuance_event["event_id"]:
                    # Issuance happened before the student left: old room was still custodian.
                    continue
            custodian = link["to_room"]
        return custodian, basis_complete, path

    def _upsert_state(
        self,
        conn: sqlite3.Connection,
        student_id: str,
        state: str,
        *,
        event_uid: str | None = None,
        room_id: str | None = None,
        roll_no: str | None = None,
        issue_no: str | None = None,
        handoff_path: list[dict[str, Any]] | None = None,
        map_edition_id: str | None = None,
        reason: str = "",
    ) -> None:
        conn.execute(
            """
            INSERT INTO issuance_state
                (student_id, state, winning_event_uid, room_id, roll_no, issue_no,
                 handoff_path_json, map_edition_id, reason, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(student_id) DO UPDATE SET
                state=excluded.state,
                winning_event_uid=excluded.winning_event_uid,
                room_id=excluded.room_id,
                roll_no=excluded.roll_no,
                issue_no=excluded.issue_no,
                handoff_path_json=excluded.handoff_path_json,
                map_edition_id=excluded.map_edition_id,
                reason=excluded.reason,
                updated_at=excluded.updated_at
            """,
            (
                student_id,
                state,
                event_uid,
                room_id,
                roll_no,
                issue_no,
                json.dumps(handoff_path or [], ensure_ascii=False),
                map_edition_id,
                reason,
                now_iso(),
            ),
        )

    # ------------------------------------------------------------ views

    def student_record(self, student_id: str) -> dict[str, Any]:
        registered = conn_row = self._conn.execute(
            "SELECT * FROM students WHERE student_id=?", (student_id,)
        ).fetchone()
        state = self._conn.execute(
            "SELECT * FROM issuance_state WHERE student_id=?", (student_id,)
        ).fetchone()
        anomalies = self._conn.execute(
            "SELECT * FROM anomalies WHERE student_id=? ORDER BY created_at", (student_id,)
        ).fetchall()
        if registered is None and state is None:
            return {
                "student_id": student_id,
                "state": STATE_NO_RECORD,
                "state_label": "未收到发卷记录",
                "registered": False,
            }
        result: dict[str, Any] = {
            "student_id": student_id,
            "registered": registered is not None,
        }
        if registered is not None:
            result["registration"] = dict(registered)
        if state is not None:
            data = dict(state)
            data["handoff_path"] = json.loads(data.pop("handoff_path_json") or "[]")
            data["state_label"] = self._state_label(data["state"])
            result["issuance"] = data
        else:
            result["issuance"] = {
                "state": STATE_NO_RECORD,
                "state_label": "未收到发卷记录",
            }
        result["anomalies"] = [dict(row) for row in anomalies]
        return result

    def roll_record(self, roll_no: str) -> dict[str, Any]:
        roll = self._conn.execute("SELECT * FROM rolls WHERE roll_no=?", (roll_no,)).fetchone()
        events = self._conn.execute(
            """
            SELECT event_uid, room_id, event_id, payload, created_at, ingested_at
              FROM events
             WHERE event_type=? AND json_extract(payload, '$.roll_no')=?
             ORDER BY ingested_at
            """,
            (EVENT_ISSUED, roll_no),
        ).fetchall()
        result: dict[str, Any] = {"roll_no": roll_no, "registered": roll is not None}
        if roll is not None:
            result["registration"] = dict(roll)
        result["issuance_events"] = [
            {
                "event_uid": row["event_uid"],
                "room_id": row["room_id"],
                "event_id": row["event_id"],
                "payload": json.loads(row["payload"]),
                "created_at": row["created_at"],
                "ingested_at": row["ingested_at"],
            }
            for row in events
        ]
        result["issued_count"] = len(events)
        return result

    def confirmed_issuance(self, roll_no: str) -> dict[str, Any] | None:
        """Return the confirmed issuance for a roll, or ``None``.

        Grading is only allowed against a roll that academic affairs has
        confirmed as actually issued to a specific student.  A ``PENDING_REVIEW``
        or anomalous issuance deliberately yields ``None`` here.
        """
        registered = self._conn.execute(
            "SELECT * FROM rolls WHERE roll_no=?", (roll_no,)
        ).fetchone()
        row = self._conn.execute(
            """
            SELECT i.student_id, i.roll_no, i.issue_no, i.map_edition_id
              FROM issuance_state i
              JOIN rolls r ON r.roll_no = i.roll_no
             WHERE i.roll_no = ? AND i.state = ?
            """,
            (roll_no, STATE_CONFIRMED),
        ).fetchone()
        if row is None:
            return None
        return {
            "student_id": row["student_id"],
            "roll_no": row["roll_no"],
            "issue_no": row["issue_no"],
            "map_edition_id": row["map_edition_id"],
            "registered_roll": dict(registered) if registered is not None else None,
        }

    def list_students(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT s.student_id, s.issue_no, s.initial_room, s.map_edition_id,
                   COALESCE(i.state, ?) AS state,
                   i.room_id AS issuing_room, i.roll_no, i.reason, i.updated_at
              FROM students s
              LEFT JOIN issuance_state i ON i.student_id = s.student_id
             ORDER BY s.student_id
            """,
            (STATE_NO_RECORD,),
        ).fetchall()
        return [
            {
                **dict(row),
                "state_label": self._state_label(row["state"]),
            }
            for row in rows
        ]

    def list_anomalies(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM anomalies ORDER BY created_at, anomaly_uid"
        ).fetchall()
        return [dict(row) for row in rows]

    def list_handoffs(self, student_id: str | None = None) -> list[dict[str, Any]]:
        if student_id is None:
            rows = self._conn.execute(
                "SELECT * FROM handoffs ORDER BY student_id, seq"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM handoffs WHERE student_id=? ORDER BY seq", (student_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def reconciliation_summary(self) -> dict[str, Any]:
        counts = {
            STATE_CONFIRMED: 0,
            STATE_PENDING: 0,
            STATE_ANOMALY: 0,
            STATE_NO_RECORD: 0,
        }
        rows = self._conn.execute(
            "SELECT state, COUNT(*) c FROM issuance_state GROUP BY state"
        ).fetchall()
        for row in rows:
            counts[row["state"]] = row["c"]
        # Registered students with no issuance state row.
        no_row = self._conn.execute(
            """
            SELECT COUNT(*) c FROM students s
             WHERE NOT EXISTS (SELECT 1 FROM issuance_state i WHERE i.student_id=s.student_id)
            """
        ).fetchone()["c"]
        counts[STATE_NO_RECORD] += no_row
        return {
            "exam_id": self.exam_id,
            "states": counts,
            "state_labels": {
                STATE_CONFIRMED: "已确认",
                STATE_PENDING: "待核",
                STATE_ANOMALY: "异常",
                STATE_NO_RECORD: "未收到发卷记录",
            },
            "anomaly_count": self._conn.execute("SELECT COUNT(*) c FROM anomalies").fetchone()["c"],
            "handoff_count": self._conn.execute("SELECT COUNT(*) c FROM handoffs").fetchone()["c"],
            "event_count": self._conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"],
        }

    @staticmethod
    def _state_label(state: str) -> str:
        return {
            STATE_CONFIRMED: "已确认",
            STATE_PENDING: "待核（交接依据未齐）",
            STATE_ANOMALY: "异常",
            STATE_NO_RECORD: "未收到发卷记录",
        }.get(state, state)
