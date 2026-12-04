"""Make-up testing round service: reservations, group reassignments, check-in.

The service is a durable SQLite database inside the academy directory
(``makeup.db``) next to ``grading.db``.  It implements the full make-up
workflow the cartography course asked for:

* academic affairs opens **one round at a time**, naming an existing *official
  grade publication number* and an integer total-score cutoff.  The eligible
  list is frozen immediately: only students whose total in that publication is
  strictly below the cutoff may book; later publications never change it.
* the round registers at most 40 individually bookable **seats**, each with a
  unique number and an integer opening / closing minute of its session.
* processing time is a server-side, monotonically non-decreasing integer
  minute.  At a seat's opening minute booking and reassignment into/out of it
  stop; reservations still not checked in when the session closes expire.
* an eligible student without a valid reservation books one empty seat; a
  student holds at most one valid reservation and, once checked in, can never
  book again.  A reservation may be cancelled before its seat opens.
* academic affairs starts a **group reassignment** with distinct students and
  each one's preference-ordered acceptable target seats.  The service chooses
  the scheme that moves the most students, breaking ties lexicographically in
  submission order (earlier preferences first; not moving ranks after every
  target).  Empty unopened seats and seats vacated by selected peers may be
  used, so swaps and relay chains are allowed; non-participants are never
  displaced.  If nobody can move, nothing is created or held.
* a pending scheme keeps every original reservation valid and only reserves
  the empty seats it needs.  Its real deadline is the earliest of the
  administrator deadline and the opening minutes of every involved seat; the
  scheme cannot be created at or after that minute and expires on it.
* the swap is applied in a single transaction only when every selected
  student confirms before the deadline.  A rejection, a cancellation of an
  original reservation, or expiry voids the whole scheme and releases the
  reserved empty seats; a cancellation only cancels the cancelling student's
  own reservation.  Late confirmations of a dead scheme never affect later
  schemes or reservations.
* every booking and every successful reassignment mints a new attendance
  voucher number.  Check-in with the *current* voucher is accepted between the
  seat's opening and closing minutes; repeating the same check-in returns the
  original record.  Old voucher numbers can never check a student in again,
  even after booking the same seat again later.

All mutating calls are serialised by one service lock and run inside
``BEGIN IMMEDIATE`` transactions, so any concurrent history has a single
serial explanation; every state change is durable SQLite state, so a restart
can continue servicing pending schemes and never exposes a half-applied swap.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from .distribution.errors import (
    CheckInWindowClosed,
    MakeupClockError,
    MakeupPublicationNotFound,
    MakeupRoundAlreadyOpen,
    MakeupRoundNotOpen,
    MakeupSeatInvalid,
    MakeupSeatLimitExceeded,
    MakeupValidationError,
    NoValidReservation,
    NotSchemeParticipant,
    SchemeAlreadyDecided,
    SchemeExpired,
    SchemeNotPending,
    SeatNotOpen,
    SeatOccupied,
    SeatReserved,
    StudentAlreadyCheckedIn,
    StudentNotEligible,
)
from .grading import GradingService
from .model import canonical_json, now_iso

# Reservation lifecycle.
RESV_HELD = "HELD"                  # current valid reservation
RESV_CANCELLED = "CANCELLED"        # cancelled by the student before opening
RESV_EXPIRED = "EXPIRED"            # session closed without check-in
RESV_SUPERSEDED = "SUPERSEDED"      # replaced by an effective group reassignment
RESV_CHECKED_IN = "CHECKED_IN"      # attendance confirmed

# Scheme lifecycle.
SCHEME_PENDING = "PENDING"
SCHEME_CONFIRMED = "CONFIRMED"      # every participant confirmed; swap applied
SCHEME_REJECTED = "REJECTED"        # a participant rejected it
SCHEME_EXPIRED = "EXPIRED"          # the effective deadline minute arrived
SCHEME_CANCELLED = "CANCELLED"      # a participant cancelled their reservation

# Roles of a seat referenced by a scheme.
SEAT_KIND_EMPTY = "RESERVED_EMPTY"  # empty seat reserved for the scheme
SEAT_KIND_FROM = "FROM_SEAT"        # a participant's original seat
SEAT_KIND_TO = "TARGET_SEAT"        # a participant's target seat

MAX_SEATS = 40

MAKEUP_SCHEMA = """
CREATE TABLE IF NOT EXISTS makeup_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS makeup_eligible (
    student_id TEXT PRIMARY KEY,
    total_score INTEGER NOT NULL,
    frozen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS makeup_seats (
    seat_no TEXT PRIMARY KEY,
    session_label TEXT NOT NULL,
    opens_at INTEGER NOT NULL,
    closes_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS makeup_reservations (
    reservation_id TEXT PRIMARY KEY,
    student_id TEXT NOT NULL,
    seat_no TEXT NOT NULL,
    voucher_no TEXT NOT NULL,
    status TEXT NOT NULL,
    created_minute INTEGER NOT NULL,
    updated_minute INTEGER NOT NULL,
    superseded_by_scheme_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_resv_student ON makeup_reservations(student_id);
CREATE UNIQUE INDEX IF NOT EXISTS uniq_held_student
    ON makeup_reservations(student_id) WHERE status = 'HELD';
CREATE UNIQUE INDEX IF NOT EXISTS uniq_held_seat
    ON makeup_reservations(seat_no) WHERE status = 'HELD';
CREATE TABLE IF NOT EXISTS makeup_schemes (
    scheme_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    requested_minute INTEGER NOT NULL,
    deadline_minute INTEGER NOT NULL,
    moves_json TEXT NOT NULL,
    submission_json TEXT NOT NULL,
    status_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS makeup_scheme_seats (
    scheme_id TEXT NOT NULL,
    seat_no TEXT NOT NULL,
    -- A seat may play several roles at once (e.g. a swap seat is both a
    -- participant's original seat and another's target); roles are kept as a
    -- JSON array of role labels on the single row for that seat.
    roles_json TEXT NOT NULL,
    PRIMARY KEY (scheme_id, seat_no)
);
CREATE TABLE IF NOT EXISTS makeup_confirmations (
    scheme_id TEXT NOT NULL,
    student_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    at_minute INTEGER NOT NULL,
    decided_at TEXT NOT NULL,
    PRIMARY KEY (scheme_id, student_id)
);
CREATE TABLE IF NOT EXISTS makeup_checkins (
    checkin_id TEXT PRIMARY KEY,
    student_id TEXT NOT NULL UNIQUE,
    reservation_id TEXT NOT NULL,
    voucher_no TEXT NOT NULL,
    seat_no TEXT NOT NULL,
    session_label TEXT NOT NULL,
    checkin_minute INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS makeup_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    minute INTEGER NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class MakeupService:
    """Durable make-up round / reservation / scheme / check-in service."""

    def __init__(
        self,
        academy_dir: Path | str,
        *,
        grading: GradingService | None = None,
    ) -> None:
        self.academy_dir = Path(academy_dir)
        self._owns_grading = grading is None
        self.grading = grading or GradingService(self.academy_dir)
        self.db_path = self.academy_dir / "makeup.db"
        self._lock = threading.RLock()
        self._conn = self._connect()

    @classmethod
    def open(cls, academy_dir: Path | str) -> "MakeupService":
        return cls(academy_dir)

    # ------------------------------------------------------------- plumbing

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
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(MAKEUP_SCHEMA)
        return conn

    def close(self) -> None:
        with self._lock:
            self._conn.close()
        if self._owns_grading:
            self.grading.close()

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

    def _tx(self) -> "MakeupService._Tx":
        return MakeupService._Tx(self._conn)

    def _meta(self, conn: sqlite3.Connection, key: str) -> str | None:
        row = conn.execute(
            "SELECT value FROM makeup_meta WHERE key=?", (key,)
        ).fetchone()
        return None if row is None else row["value"]

    def _set_meta(self, conn: sqlite3.Connection, key: str, value: Any) -> None:
        conn.execute(
            "INSERT INTO makeup_meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    def _clock(self, conn: sqlite3.Connection) -> int:
        raw = self._meta(conn, "clock_minute")
        return 0 if raw is None else int(raw)

    def _round_id(self, conn: sqlite3.Connection) -> str | None:
        return self._meta(conn, "round_id")

    def _require_round(self, conn: sqlite3.Connection) -> str:
        round_id = self._round_id(conn)
        if round_id is None:
            raise MakeupRoundNotOpen("教务尚未开放补测轮次")
        return round_id

    def _event(
        self, conn: sqlite3.Connection, minute: int, kind: str, payload: dict[str, Any]
    ) -> None:
        conn.execute(
            "INSERT INTO makeup_events(minute, kind, payload_json, created_at) "
            "VALUES (?, ?, ?, ?)",
            (minute, kind, canonical_json(payload), now_iso()),
        )

    def _next_seq(self, conn: sqlite3.Connection) -> int:
        """Allocate a durable, monotonic sequence number.

        The counter lives in ``makeup_meta`` and is incremented inside the
        caller's write transaction, so concurrent transactions serialise on
        the ``BEGIN IMMEDIATE`` write lock and two calls can never hand out the
        same number, even across restarts.
        """
        row = conn.execute(
            "SELECT value FROM makeup_meta WHERE key='id_seq'"
        ).fetchone()
        value = 1 if row is None else int(row["value"]) + 1
        self._set_meta(conn, "id_seq", value)
        return value

    # -------------------------------------------------------- simulated clock

    def advance_clock(self, minute: int) -> dict[str, Any]:
        """Move the server processing minute forward (never backwards)."""
        if not _is_int(minute) or minute < 0:
            raise MakeupValidationError("minute must be a non-negative integer")
        with self._lock, self._tx() as conn:
            current = self._clock(conn)
            if minute < current:
                raise MakeupClockError(
                    f"processing minute cannot move backwards: {minute} < {current}"
                )
            self._set_meta(conn, "clock_minute", minute)
            self._sweep(conn, minute)
            return {"clock_minute": minute, "previous_minute": current}

    def _tick(self, conn: sqlite3.Connection, minute: int | None) -> int:
        """Advance to at least ``minute`` and run time-based expiration."""
        current = self._clock(conn)
        effective = current if minute is None else minute
        if not _is_int(effective) or effective < 0:
            raise MakeupValidationError("minute must be a non-negative integer")
        if effective < current:
            raise MakeupClockError(
                f"processing minute cannot move backwards: {effective} < {current}"
            )
        if effective > current:
            self._set_meta(conn, "clock_minute", effective)
        self._sweep(conn, effective)
        return effective

    def _sweep(self, conn: sqlite3.Connection, minute: int) -> None:
        """Expire due schemes and reservations at the current minute.

        Schemes expire first so the empty seats they held are released before
        reservation expiry is evaluated; both happen inside the same write
        transaction, so readers never observe an intermediate mix.
        """
        for row in conn.execute(
            "SELECT * FROM makeup_schemes WHERE status=? AND deadline_minute<=?",
            (SCHEME_PENDING, minute),
        ).fetchall():
            self._void_scheme(
                conn,
                row,
                SCHEME_EXPIRED,
                f"到达实际截止分钟 {row['deadline_minute']}，方案失效",
                minute,
                release_origin_cancellations=False,
            )
        for row in conn.execute(
            "SELECT r.* FROM makeup_reservations r JOIN makeup_seats s "
            "ON r.seat_no = s.seat_no WHERE r.status=? AND s.closes_at<=?",
            (RESV_HELD, minute),
        ).fetchall():
            conn.execute(
                "UPDATE makeup_reservations SET status=?, updated_minute=? "
                "WHERE reservation_id=?",
                (RESV_EXPIRED, minute, row["reservation_id"]),
            )
            self._event(
                conn,
                minute,
                "RESERVATION_EXPIRED",
                {
                    "reservation_id": row["reservation_id"],
                    "student_id": row["student_id"],
                    "seat_no": row["seat_no"],
                    "voucher_no": row["voucher_no"],
                },
            )

    def _void_scheme(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        status: str,
        reason: str,
        minute: int,
        *,
        release_origin_cancellations: bool,
        cancelling_student: str | None = None,
    ) -> None:
        """Mark a non-pending scheme and release its reserved empty seats.

        Original reservations stay valid untouched; the optional
        ``cancelling_student`` is only used when a participant cancelled their
        own original reservation, in which case that single reservation is the
        one cancelled by the caller instead.
        """
        conn.execute(
            "UPDATE makeup_schemes SET status=?, status_reason=?, updated_at=? "
            "WHERE scheme_id=?",
            (status, reason, now_iso(), row["scheme_id"]),
        )
        conn.execute(
            "DELETE FROM makeup_scheme_seats WHERE scheme_id=?", (row["scheme_id"],)
        )
        self._event(
            conn,
            minute,
            "SCHEME_VOID",
            {
                "scheme_id": row["scheme_id"],
                "status": status,
                "reason": reason,
                "cancelling_student": cancelling_student,
                "release_origin_cancellations": release_origin_cancellations,
            },
        )

    # ------------------------------------------------------------- open round

    def open_round(
        self,
        *,
        publication_no: str,
        total_cutoff: int,
        seats: list[dict[str, Any]],
        round_id: str | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        """Open a make-up round bound to an existing official publication.

        The eligible-student list is frozen from that publication snapshot:
        only students with a total score strictly below ``total_cutoff`` are
        eligible, and no later publication ever changes the list.
        """
        if not _is_int(total_cutoff) or total_cutoff < 0:
            raise MakeupValidationError("total_cutoff must be a non-negative integer")
        cleaned_seats = self._clean_seats(seats)
        try:
            publication = self.grading.publication_view(publication_no)
        except Exception as exc:  # publication missing/corrupt
            raise MakeupPublicationNotFound(
                f"正式成绩发布 {publication_no!r} 不存在或不可读: {exc}"
            ) from exc

        with self._lock, self._tx() as conn:
            minute = self._tick(conn, now)
            if self._round_id(conn) is not None:
                raise MakeupRoundAlreadyOpen(
                    f"补测轮次 {self._round_id(conn)!r} 仍开放，每轮考试同时只开一轮"
                )
            rid = round_id or f"MAKEUP-{publication_no}-{self._next_seq(conn):04d}"
            eligible: list[dict[str, Any]] = []
            details = publication["details"]
            for roll_no, detail in details.items():
                total = int(detail["total_score"])
                if total < int(total_cutoff):
                    eligible.append(
                        {
                            "student_id": str(detail["student_id"]),
                            "roll_no": roll_no,
                            "total_score": total,
                        }
                    )
            eligible.sort(key=lambda item: item["student_id"])
            stamp = now_iso()
            self._set_meta(conn, "round_id", rid)
            self._set_meta(conn, "publication_no", publication_no)
            self._set_meta(conn, "total_cutoff", int(total_cutoff))
            self._set_meta(conn, "opened_at", stamp)
            conn.executemany(
                "INSERT INTO makeup_eligible(student_id, total_score, frozen_at) "
                "VALUES (?, ?, ?)",
                [(item["student_id"], item["total_score"], stamp) for item in eligible],
            )
            conn.executemany(
                "INSERT INTO makeup_seats(seat_no, session_label, opens_at, closes_at) "
                "VALUES (?, ?, ?, ?)",
                [
                    (
                        item["seat_no"],
                        item["session_label"],
                        item["opens_at"],
                        item["closes_at"],
                    )
                    for item in cleaned_seats
                ],
            )
            self._event(
                conn,
                minute,
                "ROUND_OPENED",
                {
                    "round_id": rid,
                    "publication_no": publication_no,
                    "total_cutoff": int(total_cutoff),
                    "eligible_students": [item["student_id"] for item in eligible],
                    "seats": [item["seat_no"] for item in cleaned_seats],
                },
            )
            return self.round_view(conn)

    @staticmethod
    def _clean_seats(seats: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not isinstance(seats, list) or not seats:
            raise MakeupValidationError("至少登记一个可预约席位")
        if len(seats) > MAX_SEATS:
            raise MakeupSeatLimitExceeded(f"每轮最多登记 {MAX_SEATS} 个席位")
        cleaned: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in seats:
            if not isinstance(raw, dict):
                raise MakeupSeatInvalid("seat entries must be objects")
            seat_no = str(raw.get("seat_no", "")).strip()
            if not seat_no:
                raise MakeupSeatInvalid("seat_no is required")
            if seat_no in seen:
                raise MakeupSeatInvalid(f"duplicate seat number {seat_no!r}")
            opens_at = raw.get("opens_at")
            closes_at = raw.get("closes_at")
            if not _is_int(opens_at) or not _is_int(closes_at):
                raise MakeupSeatInvalid(
                    f"seat {seat_no!r}: opens_at/closes_at must be integers"
                )
            if opens_at < 0 or closes_at <= opens_at:
                raise MakeupSeatInvalid(
                    f"seat {seat_no!r}: require 0 <= opens_at < closes_at"
                )
            seen.add(seat_no)
            cleaned.append(
                {
                    "seat_no": seat_no,
                    "session_label": str(raw.get("session_label") or f"session-{seat_no}"),
                    "opens_at": int(opens_at),
                    "closes_at": int(closes_at),
                }
            )
        return cleaned

    # ------------------------------------------------------------- queries

    def round_view(self, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        def _build(c: sqlite3.Connection) -> dict[str, Any]:
            round_id = self._round_id(c)
            if round_id is None:
                return {"open": False, "clock_minute": self._clock(c)}
            seats = [
                {
                    "seat_no": row["seat_no"],
                    "session_label": row["session_label"],
                    "opens_at": row["opens_at"],
                    "closes_at": row["closes_at"],
                }
                for row in c.execute(
                    "SELECT * FROM makeup_seats ORDER BY opens_at, seat_no"
                ).fetchall()
            ]
            eligible = [
                {"student_id": row["student_id"], "total_score": row["total_score"]}
                for row in c.execute(
                    "SELECT * FROM makeup_eligible ORDER BY student_id"
                ).fetchall()
            ]
            held = c.execute(
                "SELECT COUNT(*) AS n FROM makeup_reservations WHERE status=?",
                (RESV_HELD,),
            ).fetchone()["n"]
            return {
                "open": True,
                "round_id": round_id,
                "publication_no": self._meta(c, "publication_no"),
                "total_cutoff": int(self._meta(c, "total_cutoff")),
                "opened_at": self._meta(c, "opened_at"),
                "clock_minute": self._clock(c),
                "seat_limit": MAX_SEATS,
                "seats": seats,
                "eligible_students": eligible,
                "eligible_count": len(eligible),
                "held_reservation_count": int(held),
            }

        if conn is not None:
            return _build(conn)
        with self._lock:
            return _build(self._conn)

    def eligible_students(self) -> list[dict[str, Any]]:
        with self._lock:
            view = self.round_view()
        return view.get("eligible_students", [])

    def seats(self) -> list[dict[str, Any]]:
        with self._lock:
            view = self.round_view()
        return view.get("seats", [])

    def _seat_row(self, conn: sqlite3.Connection, seat_no: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM makeup_seats WHERE seat_no=?", (seat_no,)
        ).fetchone()
        if row is None:
            raise MakeupSeatInvalid(f"未知席位 {seat_no!r}")
        return row

    def _eligible(self, conn: sqlite3.Connection, student_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM makeup_eligible WHERE student_id=?", (student_id,)
        ).fetchone()
        if row is None:
            raise StudentNotEligible(
                f"学生 {student_id!r} 不在本轮冻结的补测名单内"
            )
        return row

    def _held_reservation(
        self, conn: sqlite3.Connection, student_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM makeup_reservations WHERE student_id=? AND status=?",
            (student_id, RESV_HELD),
        ).fetchone()

    def _has_checked_in(self, conn: sqlite3.Connection, student_id: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM makeup_checkins WHERE student_id=?", (student_id,)
        ).fetchone() is not None

    def _seat_held_by_scheme(
        self, conn: sqlite3.Connection, seat_no: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM makeup_scheme_seats WHERE seat_no=? "
            "AND scheme_id IN (SELECT scheme_id FROM makeup_schemes WHERE status=?)",
            (seat_no, SCHEME_PENDING),
        ).fetchone()

    def _pending_scheme_of(
        self, conn: sqlite3.Connection, student_id: str
    ) -> sqlite3.Row | None:
        for row in conn.execute(
            "SELECT * FROM makeup_schemes WHERE status=?", (SCHEME_PENDING,)
        ).fetchall():
            moves = json.loads(row["moves_json"])
            if any(move["student_id"] == student_id for move in moves):
                return row
        return None

    # --------------------------------------------------------- reservations

    def book_seat(
        self, *, student_id: str, seat_no: str, now: int | None = None
    ) -> dict[str, Any]:
        """Book one empty, unopened seat for an eligible student."""
        with self._lock, self._tx() as conn:
            minute = self._tick(conn, now)
            round_id = self._require_round(conn)
            self._eligible(conn, student_id)
            seat = self._seat_row(conn, seat_no)
            if int(seat["opens_at"]) <= minute:
                raise SeatNotOpen(
                    f"席位 {seat_no!r} 已于分钟 {seat['opens_at']} 开场，停止预约"
                )
            occupied = conn.execute(
                "SELECT 1 FROM makeup_reservations WHERE seat_no=? AND status=?",
                (seat_no, RESV_HELD),
            ).fetchone()
            if occupied is not None:
                raise SeatOccupied(f"席位 {seat_no!r} 已被预约")
            # A pending scheme reserves the empty seats it needs; those seats
            # cannot be booked or targeted by anyone else until it resolves.
            if self._seat_held_by_scheme(conn, seat_no) is not None:
                raise SeatReserved(
                    f"空席 {seat_no!r} 已被待确认改签方案保留，不能再预约"
                )
            if self._has_checked_in(conn, student_id):
                raise StudentAlreadyCheckedIn(
                    f"学生 {student_id!r} 已到场，不能重新预约"
                )
            held = self._held_reservation(conn, student_id)
            if held is not None:
                raise SeatOccupied(
                    f"学生 {student_id!r} 已有有效预约 {held['reservation_id']}，"
                    "同一学生至多一个有效预约"
                )
            seq = self._next_seq(conn)
            reservation_id = f"RSV-{seq:05d}"
            voucher_no = f"VCH-{round_id}-{seq:05d}"
            stamp = now_iso()
            conn.execute(
                "INSERT INTO makeup_reservations(reservation_id, student_id, seat_no, "
                "voucher_no, status, created_minute, updated_minute, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    reservation_id, student_id, seat_no, voucher_no, RESV_HELD,
                    minute, minute, stamp,
                ),
            )
            self._event(
                conn,
                minute,
                "SEAT_BOOKED",
                {
                    "reservation_id": reservation_id,
                    "student_id": student_id,
                    "seat_no": seat_no,
                    "voucher_no": voucher_no,
                },
            )
            return self.reservation_view(conn, reservation_id)

    def cancel_reservation(
        self, *, student_id: str, now: int | None = None
    ) -> dict[str, Any]:
        """Cancel the student's current reservation before its seat opens."""
        with self._lock, self._tx() as conn:
            minute = self._tick(conn, now)
            self._require_round(conn)
            held = self._held_reservation(conn, student_id)
            if held is None:
                raise NoValidReservation(
                    f"学生 {student_id!r} 没有可取消的有效预约"
                )
            seat = self._seat_row(conn, held["seat_no"])
            if int(seat["opens_at"]) <= minute:
                raise SeatNotOpen(
                    f"席位 {held['seat_no']!r} 已开场，不能取消预约"
                )
            # If the student is taking part in a pending scheme, that whole
            # scheme becomes ineffective; only this student's reservation is
            # then cancelled, everyone else keeps theirs.
            scheme_row = self._pending_scheme_of(conn, student_id)
            if scheme_row is not None:
                self._void_scheme(
                    conn,
                    scheme_row,
                    SCHEME_CANCELLED,
                    f"参与学生 {student_id} 取消原预约，整组方案不生效",
                    minute,
                    release_origin_cancellations=True,
                    cancelling_student=student_id,
                )
            conn.execute(
                "UPDATE makeup_reservations SET status=?, updated_minute=? "
                "WHERE reservation_id=?",
                (RESV_CANCELLED, minute, held["reservation_id"]),
            )
            self._event(
                conn,
                minute,
                "RESERVATION_CANCELLED",
                {
                    "reservation_id": held["reservation_id"],
                    "student_id": student_id,
                    "seat_no": held["seat_no"],
                    "voided_scheme_id": None
                    if scheme_row is None
                    else scheme_row["scheme_id"],
                },
            )
            return {
                "cancelled": True,
                "reservation_id": held["reservation_id"],
                "student_id": student_id,
                "seat_no": held["seat_no"],
                "minute": minute,
                "voided_scheme_id": None
                if scheme_row is None
                else scheme_row["scheme_id"],
            }

    def reservation_view(
        self, conn: sqlite3.Connection, reservation_id: str
    ) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM makeup_reservations WHERE reservation_id=?",
            (reservation_id,),
        ).fetchone()
        if row is None:
            raise MakeupValidationError(f"未知预约 {reservation_id!r}")
        seat = self._seat_row(conn, row["seat_no"])
        return {
            "reservation_id": row["reservation_id"],
            "student_id": row["student_id"],
            "seat_no": row["seat_no"],
            "session_label": seat["session_label"],
            "opens_at": seat["opens_at"],
            "closes_at": seat["closes_at"],
            "voucher_no": row["voucher_no"],
            "status": row["status"],
            "created_minute": row["created_minute"],
            "updated_minute": row["updated_minute"],
            "superseded_by_scheme_id": row["superseded_by_scheme_id"],
            "created_at": row["created_at"],
        }

    def list_reservations(self, *, include_closed: bool = False) -> list[dict[str, Any]]:
        with self._lock, self._tx() as conn:
            if self._round_id(conn) is None:
                return []
            if include_closed:
                rows = conn.execute(
                    "SELECT reservation_id FROM makeup_reservations ORDER BY rowid"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT reservation_id FROM makeup_reservations WHERE status=? "
                    "ORDER BY rowid",
                    (RESV_HELD,),
                ).fetchall()
            return [self.reservation_view(conn, row["reservation_id"]) for row in rows]

    def reservation_for_student(self, student_id: str) -> dict[str, Any] | None:
        with self._lock, self._tx() as conn:
            if self._round_id(conn) is None:
                return None
            held = self._held_reservation(conn, student_id)
            return None if held is None else self.reservation_view(conn, held["reservation_id"])

    # ----------------------------------------------------- group reassignment

    def create_group_reassignment(
        self,
        *,
        submissions: list[dict[str, Any]],
        deadline_minute: int,
        scheme_id: str | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        """Create the best common pending reassignment scheme for one group.

        ``submissions`` keeps the submitted student order; each entry is
        ``{"student_id": ..., "targets": [seat_no, ...]}`` with the targets in
        preference order.  Non-selected students keep their original seats and
        are not part of the produced scheme.
        """
        if not _is_int(deadline_minute) or deadline_minute < 0:
            raise MakeupValidationError("deadline_minute must be a non-negative integer")
        if not isinstance(submissions, list) or not submissions:
            raise MakeupValidationError("submissions must be a non-empty list")

        with self._lock, self._tx() as conn:
            minute = self._tick(conn, now)
            round_id = self._require_round(conn)

            # ---- validate the submission shape and every participant's state
            students: list[str] = []
            preferences: dict[str, list[str]] = {}
            for entry in submissions:
                if not isinstance(entry, dict):
                    raise MakeupValidationError("each submission entry must be an object")
                student_id = str(entry.get("student_id", "")).strip()
                if not student_id:
                    raise MakeupValidationError("student_id is required")
                if student_id in students:
                    raise MakeupValidationError(
                        f"学生 {student_id!r} 在同一组改签中重复出现"
                    )
                targets = entry.get("targets") or []
                if not isinstance(targets, list) or not targets:
                    raise MakeupValidationError(
                        f"学生 {student_id!r} 需要至少一个可接受目标席"
                    )
                cleaned_targets = [str(item) for item in targets]
                if len(set(cleaned_targets)) != len(cleaned_targets):
                    raise MakeupValidationError(
                        f"学生 {student_id!r} 的目标席重复"
                    )
                students.append(student_id)
                preferences[student_id] = cleaned_targets

            origins: dict[str, str] = {}
            origin_owner: dict[str, str] = {}
            for student_id in students:
                self._eligible(conn, student_id)
                held = self._held_reservation(conn, student_id)
                if held is None:
                    raise NoValidReservation(
                        f"学生 {student_id!r} 没有未开场的有效预约，不能参加联组改签"
                    )
                seat = self._seat_row(conn, held["seat_no"])
                if int(seat["opens_at"]) <= minute:
                    raise SeatNotOpen(
                        f"学生 {student_id!r} 的原席 {held['seat_no']!r} 已开场"
                    )
                if self._pending_scheme_of(conn, student_id) is not None:
                    raise SchemeAlreadyDecided(
                        f"学生 {student_id!r} 已在其他待确认改签中"
                    )
                origins[student_id] = held["seat_no"]
                origin_owner[held["seat_no"]] = student_id
                for target in preferences[student_id]:
                    target_seat = self._seat_row(conn, target)  # unknown seat -> error
                    if int(target_seat["opens_at"]) <= minute:
                        raise SeatNotOpen(
                            f"学生 {student_id!r} 的目标席 {target!r} 已开场，"
                            "开场后停止改签"
                        )
                if held["seat_no"] in preferences[student_id]:
                    raise MakeupValidationError(
                        f"学生 {student_id!r} 的目标席不能包含自己的原席 "
                        f"{held['seat_no']!r}"
                    )

            # Empty seats: no held reservation and not reserved by another
            # pending scheme.  Everything else can only be used when the
            # selected peer sitting there vacates it.
            empty_available: set[str] = set()
            for seat_row in conn.execute("SELECT seat_no FROM makeup_seats").fetchall():
                seat_no = seat_row["seat_no"]
                occupied = conn.execute(
                    "SELECT 1 FROM makeup_reservations WHERE seat_no=? AND status=?",
                    (seat_no, RESV_HELD),
                ).fetchone()
                if occupied is None and self._seat_held_by_scheme(conn, seat_no) is None:
                    empty_available.add(seat_no)

            assignment = self._solve(students, preferences, origins, empty_available)
            if not assignment:
                # Nobody can move: leave no reservation change and no hold.
                self._event(
                    conn,
                    minute,
                    "GROUP_REASSIGNMENT_NOOP",
                    {"submission_students": students, "reason": "no feasible move"},
                )
                return {
                    "scheme_created": False,
                    "scheme_id": None,
                    "selected": [],
                    "not_selected": students,
                    "minute": minute,
                }

            moves: list[dict[str, Any]] = []
            involved_seats: set[str] = set()
            for student_id in students:
                choice = assignment.get(student_id)
                if choice is None:
                    continue
                rank, target = choice
                moves.append(
                    {
                        "student_id": student_id,
                        "from_seat": origins[student_id],
                        "to_seat": target,
                        "preference_rank": rank,
                    }
                )
                involved_seats.add(origins[student_id])
                involved_seats.add(target)

            # Real deadline = earliest of the administrator deadline and the
            # opening minutes of every involved original/target seat.
            effective_deadline = int(deadline_minute)
            for seat_no in involved_seats:
                effective_deadline = min(
                    effective_deadline, int(self._seat_row(conn, seat_no)["opens_at"])
                )
            if minute >= effective_deadline:
                raise SchemeExpired(
                    f"实际截止分钟为 {effective_deadline}，当前分钟 {minute} "
                    "已到或超过，不能建立方案"
                )

            sid = scheme_id or f"SCH-{self._next_seq(conn):05d}"
            if conn.execute(
                "SELECT 1 FROM makeup_schemes WHERE scheme_id=?", (sid,)
            ).fetchone() is not None:
                raise MakeupValidationError(f"方案编号 {sid!r} 已存在")
            stamp = now_iso()
            conn.execute(
                "INSERT INTO makeup_schemes(scheme_id, status, requested_minute, "
                "deadline_minute, moves_json, submission_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sid,
                    SCHEME_PENDING,
                    minute,
                    effective_deadline,
                    canonical_json(moves),
                    canonical_json(
                        [
                            {"student_id": s, "targets": preferences[s]}
                            for s in students
                        ]
                    ),
                    stamp,
                    stamp,
                ),
            )
            selected_students = {move["student_id"] for move in moves}
            seat_roles: dict[str, list[str]] = {}

            def add_role(seat_no: str, role: str) -> None:
                seat_roles.setdefault(seat_no, [])
                if role not in seat_roles[seat_no]:
                    seat_roles[seat_no].append(role)

            for move in moves:
                add_role(move["from_seat"], SEAT_KIND_FROM)
                add_role(move["to_seat"], SEAT_KIND_TO)
                if move["to_seat"] in empty_available:
                    add_role(move["to_seat"], SEAT_KIND_EMPTY)
            conn.executemany(
                "INSERT INTO makeup_scheme_seats(scheme_id, seat_no, roles_json) "
                "VALUES (?, ?, ?)",
                [
                    (sid, seat_no, canonical_json(roles))
                    for seat_no, roles in sorted(seat_roles.items())
                ],
            )
            self._event(
                conn,
                minute,
                "SCHEME_CREATED",
                {
                    "scheme_id": sid,
                    "deadline_minute": effective_deadline,
                    "requested_deadline_minute": int(deadline_minute),
                    "moves": moves,
                    "selected_students": sorted(selected_students),
                    "not_selected": [s for s in students if s not in selected_students],
                    "reserved_empty_seats": sorted(
                        move["to_seat"]
                        for move in moves
                        if move["to_seat"] in empty_available
                    ),
                },
            )
            return self.scheme_view(conn, sid)

    @staticmethod
    def _solve(
        students: list[str],
        preferences: dict[str, list[str]],
        origins: dict[str, str],
        empty_available: set[str],
    ) -> dict[str, tuple[int, str] | None]:
        """Choose the maximum-size, lexicographically earliest feasible scheme.

        Each student's options are tried in preference order, with "do not
        move" ranked after every target.  A target seat is feasible when it is
        either an unheld, unreserved empty seat or the original seat of another
        selected student who therefore vacates it; two moves can never take the
        same target.
        """
        n = len(students)
        origin_of_student = {student: origins[student] for student in students}
        # Only original seats of *participating* students may be vacated within
        # the scheme.  A seat held by anyone else is never a valid target.
        participant_origin_seats = set(origin_of_student.values())
        owner_of_origin = {seat: student for student, seat in origin_of_student.items()}
        best: dict[str, tuple[int, str] | None] | None = None
        best_count = -1
        current: dict[str, tuple[int, str] | None] = {}
        occupied: set[str] = set()

        def leaf_feasible() -> bool:
            selected = {s for s, choice in current.items() if choice is not None}
            for student, choice in current.items():
                if choice is None:
                    continue
                _, target = choice
                if target in owner_of_origin:
                    # An occupied seat may only be taken from a selected peer
                    # who moves out of it; non-participants keep their seats.
                    if owner_of_origin[target] not in selected:
                        return False
            return True

        def search(i: int, selected_so_far: int) -> None:
            nonlocal best, best_count
            if selected_so_far + (n - i) < best_count:
                return  # cannot even tie the best feasible count found so far
            if i == n:
                if selected_so_far <= best_count or not leaf_feasible():
                    return
                best_count = selected_so_far
                best = dict(current)
                return
            student = students[i]
            # Preference order first; "do not move" is the worst-ranked option.
            options: list[tuple[int, str] | None] = [
                (rank, seat) for rank, seat in enumerate(preferences[student], start=1)
            ]
            options.append(None)
            for option in options:
                if option is None:
                    current[student] = None
                    search(i + 1, selected_so_far)
                else:
                    _, target = option
                    if target in occupied:
                        continue  # another move already takes this seat
                    if not (
                        target in empty_available
                        or target in participant_origin_seats
                    ):
                        continue  # held by a non-participant: cannot displace
                    occupied.add(target)
                    current[student] = option
                    search(i + 1, selected_so_far + 1)
                    occupied.discard(target)
                if best_count == n:
                    return  # global optimum reached; lex-first, stop early
            current.pop(student, None)

        search(0, 0)
        if best is None or not any(choice is not None for choice in best.values()):
            return {}
        return best

    # --------------------------------------------------------- confirmations

    def _load_scheme(self, conn: sqlite3.Connection, scheme_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM makeup_schemes WHERE scheme_id=?", (scheme_id,)
        ).fetchone()
        if row is None:
            raise SchemeNotPending(f"未知改签方案 {scheme_id!r}")
        return row

    def confirm_scheme(
        self, *, scheme_id: str, student_id: str, now: int | None = None
    ) -> dict[str, Any]:
        """Record one selected student's confirmation before the deadline."""
        with self._lock, self._tx() as conn:
            minute = self._tick(conn, now)
            row = self._load_scheme(conn, scheme_id)
            moves = json.loads(row["moves_json"])
            participants = [move["student_id"] for move in moves]
            if student_id not in participants:
                raise NotSchemeParticipant(
                    f"学生 {student_id!r} 不是方案 {scheme_id} 的获选人"
                )
            existing = conn.execute(
                "SELECT * FROM makeup_confirmations WHERE scheme_id=? AND student_id=?",
                (scheme_id, student_id),
            ).fetchone()
            if existing is not None:
                if existing["decision"] == "REJECTED":
                    raise SchemeAlreadyDecided(
                        f"学生 {student_id} 已拒绝方案 {scheme_id}"
                    )
                # Repeated confirmation never changes the state twice: return
                # the current scheme view whether it is still pending or has
                # already been applied by the other confirmations.
                return self.scheme_view(conn, scheme_id)
            if row["status"] != SCHEME_PENDING:
                if row["status"] == SCHEME_EXPIRED:
                    raise SchemeExpired(f"方案 {scheme_id} 已失效：{row['status_reason']}")
                raise SchemeNotPending(
                    f"方案 {scheme_id} 状态为 {row['status']}，不能再确认"
                )
            conn.execute(
                "INSERT INTO makeup_confirmations(scheme_id, student_id, decision, "
                "at_minute, decided_at) VALUES (?, ?, 'CONFIRMED', ?, ?)",
                (scheme_id, student_id, minute, now_iso()),
            )
            self._event(
                conn,
                minute,
                "SCHEME_CONFIRMATION",
                {"scheme_id": scheme_id, "student_id": student_id, "decision": "CONFIRMED"},
            )
            confirmed_rows = conn.execute(
                "SELECT student_id FROM makeup_confirmations WHERE scheme_id=? "
                "AND decision='CONFIRMED'",
                (scheme_id,),
            ).fetchall()
            if {r["student_id"] for r in confirmed_rows} == set(participants):
                self._apply_scheme(conn, row, moves, minute)
            return self.scheme_view(conn, scheme_id)

    def reject_scheme(
        self, *, scheme_id: str, student_id: str, now: int | None = None
    ) -> dict[str, Any]:
        """Reject the scheme: the whole group swap becomes ineffective."""
        with self._lock, self._tx() as conn:
            minute = self._tick(conn, now)
            row = self._load_scheme(conn, scheme_id)
            moves = json.loads(row["moves_json"])
            participants = [move["student_id"] for move in moves]
            if student_id not in participants:
                raise NotSchemeParticipant(
                    f"学生 {student_id!r} 不是方案 {scheme_id} 的获选人"
                )
            if row["status"] != SCHEME_PENDING:
                if row["status"] == SCHEME_EXPIRED:
                    raise SchemeExpired(f"方案 {scheme_id} 已失效：{row['status_reason']}")
                raise SchemeNotPending(
                    f"方案 {scheme_id} 状态为 {row['status']}，不能再拒绝"
                )
            existing = conn.execute(
                "SELECT 1 FROM makeup_confirmations WHERE scheme_id=? AND student_id=?",
                (scheme_id, student_id),
            ).fetchone()
            if existing is not None:
                raise SchemeAlreadyDecided(
                    f"学生 {student_id} 对方案 {scheme_id} 已有决定"
                )
            conn.execute(
                "INSERT INTO makeup_confirmations(scheme_id, student_id, decision, "
                "at_minute, decided_at) VALUES (?, ?, 'REJECTED', ?, ?)",
                (scheme_id, student_id, minute, now_iso()),
            )
            self._void_scheme(
                conn,
                row,
                SCHEME_REJECTED,
                f"获选学生 {student_id} 拒绝，整组方案不生效",
                minute,
                release_origin_cancellations=False,
            )
            self._event(
                conn,
                minute,
                "SCHEME_CONFIRMATION",
                {"scheme_id": scheme_id, "student_id": student_id, "decision": "REJECTED"},
            )
            return self.scheme_view(conn, scheme_id)

    def _apply_scheme(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        moves: list[dict[str, Any]],
        minute: int,
    ) -> None:
        """Apply every move atomically and mint fresh voucher numbers."""
        round_id = self._require_round(conn)
        new_reservations: list[dict[str, Any]] = []
        for move in moves:
            student_id = move["student_id"]
            held = self._held_reservation(conn, student_id)
            if held is None or held["seat_no"] != move["from_seat"]:
                # Defensive: all participants were re-validated by the sweep
                # and the cancellation path voids the scheme first.
                raise SchemeNotPending(
                    f"学生 {student_id} 的原预约已变化，方案不能生效"
                )
            seq = self._next_seq(conn)
            new_id = f"RSV-{seq:05d}"
            new_voucher = f"VCH-{round_id}-{seq:05d}"
            new_reservations.append(
                {
                    "reservation_id": new_id,
                    "student_id": student_id,
                    "seat_no": move["to_seat"],
                    "voucher_no": new_voucher,
                    "old_reservation_id": held["reservation_id"],
                    "old_voucher_no": held["voucher_no"],
                }
            )
        # Two-phase update inside this single transaction: supersede old rows,
        # then insert the new HELD rows.  Readers holding another connection
        # only ever see the before-state or the complete after-state.
        for item in new_reservations:
            conn.execute(
                "UPDATE makeup_reservations SET status=?, updated_minute=?, "
                "superseded_by_scheme_id=? WHERE reservation_id=?",
                (
                    RESV_SUPERSEDED,
                    minute,
                    row["scheme_id"],
                    item["old_reservation_id"],
                ),
            )
        stamp = now_iso()
        for item in new_reservations:
            conn.execute(
                "INSERT INTO makeup_reservations(reservation_id, student_id, seat_no, "
                "voucher_no, status, created_minute, updated_minute, "
                "superseded_by_scheme_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    item["reservation_id"],
                    item["student_id"],
                    item["seat_no"],
                    item["voucher_no"],
                    RESV_HELD,
                    minute,
                    minute,
                    row["scheme_id"],
                    stamp,
                ),
            )
        conn.execute(
            "DELETE FROM makeup_scheme_seats WHERE scheme_id=?", (row["scheme_id"],)
        )
        conn.execute(
            "UPDATE makeup_schemes SET status=?, status_reason=?, updated_at=? "
            "WHERE scheme_id=?",
            (SCHEME_CONFIRMED, "全部获选人确认，改签一次性生效", stamp, row["scheme_id"]),
        )
        self._event(
            conn,
            minute,
            "SCHEME_APPLIED",
            {
                "scheme_id": row["scheme_id"],
                "moves": [
                    {
                        "student_id": item["student_id"],
                        "seat_no": item["seat_no"],
                        "reservation_id": item["reservation_id"],
                        "voucher_no": item["voucher_no"],
                        "old_reservation_id": item["old_reservation_id"],
                        "old_voucher_no": item["old_voucher_no"],
                    }
                    for item in new_reservations
                ],
            },
        )

    def scheme_view(self, conn: sqlite3.Connection, scheme_id: str) -> dict[str, Any]:
        row = self._load_scheme(conn, scheme_id)
        moves = json.loads(row["moves_json"])
        confirmations = {
            r["student_id"]: {
                "decision": r["decision"],
                "at_minute": r["at_minute"],
                "decided_at": r["decided_at"],
            }
            for r in conn.execute(
                "SELECT * FROM makeup_confirmations WHERE scheme_id=?", (scheme_id,)
            ).fetchall()
        }
        held_seats = [
            {"seat_no": r["seat_no"], "roles": json.loads(r["roles_json"])}
            for r in conn.execute(
                "SELECT * FROM makeup_scheme_seats WHERE scheme_id=? ORDER BY seat_no",
                (scheme_id,),
            ).fetchall()
        ]
        participants = [move["student_id"] for move in moves]
        confirmed = [
            student for student in participants
            if confirmations.get(student, {}).get("decision") == "CONFIRMED"
        ]
        return {
            "scheme_created": True,
            "scheme_id": row["scheme_id"],
            "status": row["status"],
            "status_reason": row["status_reason"],
            "requested_minute": row["requested_minute"],
            "deadline_minute": row["deadline_minute"],
            "clock_minute": self._clock(conn),
            "expired": self._clock(conn) >= row["deadline_minute"]
            if row["status"] == SCHEME_PENDING
            else False,
            "moves": moves,
            "participants": participants,
            "confirmations": confirmations,
            "confirmed_students": confirmed,
            "confirmation_progress": {
                "confirmed": len(confirmed),
                "required": len(participants),
                "complete": len(confirmed) == len(participants)
                and row["status"] == SCHEME_CONFIRMED,
            },
            "reserved_empty_seats": [
                item["seat_no"] for item in held_seats if SEAT_KIND_EMPTY in item["roles"]
            ],
            "held_seats": held_seats,
            "submission": json.loads(row["submission_json"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get_scheme(self, scheme_id: str) -> dict[str, Any]:
        with self._lock, self._tx() as conn:
            return self.scheme_view(conn, scheme_id)

    def list_schemes(self, *, pending_only: bool = False) -> list[dict[str, Any]]:
        with self._lock, self._tx() as conn:
            if self._round_id(conn) is None:
                return []
            if pending_only:
                rows = conn.execute(
                    "SELECT scheme_id FROM makeup_schemes WHERE status=? ORDER BY rowid",
                    (SCHEME_PENDING,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT scheme_id FROM makeup_schemes ORDER BY rowid"
                ).fetchall()
            return [self.scheme_view(conn, row["scheme_id"]) for row in rows]

    # ------------------------------------------------------------- check-in

    def check_in(
        self,
        *,
        student_id: str,
        voucher_no: str,
        now: int | None = None,
    ) -> dict[str, Any]:
        """Confirm attendance with the current voucher within the seat window."""
        with self._lock, self._tx() as conn:
            minute = self._tick(conn, now)
            self._require_round(conn)
            existing = conn.execute(
                "SELECT * FROM makeup_checkins WHERE student_id=?", (student_id,)
            ).fetchone()
            if existing is not None:
                # Repeating the same check-in always returns the original record.
                return {**dict(existing), "replayed": True}
            held = self._held_reservation(conn, student_id)
            if held is None:
                raise NoValidReservation(
                    f"学生 {student_id!r} 没有当前有效预约，不能到场"
                )
            if held["voucher_no"] != voucher_no:
                # Old voucher numbers (including from a superseded reservation)
                # can never check the student in again.
                raise MakeupValidationError(
                    f"凭证 {voucher_no!r} 不是学生 {student_id!r} 的当前有效凭证 "
                    f"（当前为 {held['voucher_no']!r}）"
                )
            seat = self._seat_row(conn, held["seat_no"])
            if not (int(seat["opens_at"]) <= minute < int(seat["closes_at"])):
                raise CheckInWindowClosed(
                    f"席位 {held['seat_no']!r} 的到场窗口为 "
                    f"[{seat['opens_at']}, {seat['closes_at']})，当前分钟 {minute}"
                )
            seq = self._next_seq(conn)
            checkin_id = f"CHK-{seq:05d}"
            stamp = now_iso()
            conn.execute(
                "INSERT INTO makeup_checkins(checkin_id, student_id, reservation_id, "
                "voucher_no, seat_no, session_label, checkin_minute, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    checkin_id,
                    student_id,
                    held["reservation_id"],
                    voucher_no,
                    held["seat_no"],
                    seat["session_label"],
                    minute,
                    stamp,
                ),
            )
            conn.execute(
                "UPDATE makeup_reservations SET status=?, updated_minute=? "
                "WHERE reservation_id=?",
                (RESV_CHECKED_IN, minute, held["reservation_id"]),
            )
            self._event(
                conn,
                minute,
                "CHECKED_IN",
                {
                    "checkin_id": checkin_id,
                    "student_id": student_id,
                    "seat_no": held["seat_no"],
                    "voucher_no": voucher_no,
                    "reservation_id": held["reservation_id"],
                },
            )
            row = conn.execute(
                "SELECT * FROM makeup_checkins WHERE checkin_id=?", (checkin_id,)
            ).fetchone()
            return {**dict(row), "replayed": False}

    def list_checkins(self) -> list[dict[str, Any]]:
        with self._lock, self._tx() as conn:
            if self._round_id(conn) is None:
                return []
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM makeup_checkins ORDER BY checkin_minute, rowid"
                ).fetchall()
            ]

    def checkin_for_student(self, student_id: str) -> dict[str, Any] | None:
        with self._lock, self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM makeup_checkins WHERE student_id=?", (student_id,)
            ).fetchone()
            return None if row is None else dict(row)

    # -------------------------------------------------------------- event log

    def events(self) -> list[dict[str, Any]]:
        with self._lock, self._tx() as conn:
            return [
                {
                    "seq": row["seq"],
                    "minute": row["minute"],
                    "kind": row["kind"],
                    "payload": json.loads(row["payload_json"]),
                    "created_at": row["created_at"],
                }
                for row in conn.execute(
                    "SELECT * FROM makeup_events ORDER BY seq"
                ).fetchall()
            ]
