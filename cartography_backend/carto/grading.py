"""Grading, erratum, review-round and result-publication service.

The service lives next to the academic-affairs node and uses its own durable
SQLite database inside the same academy directory (``grading.db``).  It models
the post-exam workflow the cartography teacher asked for:

* academic affairs registers the **original answer sheet** of a paper roll once
  (per-question *cell numbers*; blank answers are allowed).  Resubmitting the
  identical original sheet returns the stored registration; a different sheet
  for the same roll is rejected.
* a sheet may arrive before the room ledger.  Scores can only be produced once
  academic affairs has confirmed that the roll was really handed to a student;
  the student, print issue and pinned map edition then come from that
  confirmed issuance, never from the sheet.
* each ``issue_no + map_edition_id`` pair owns its own scoring rules.  Every
  question has a fixed question number and an integer full score.  A rule maps
  cell numbers to integer points in ``[0, full_score]`` (unlisted cells and
  blanks score zero).  Rewriting the map itself never changes the rules of an
  already printed issue.
* the academic office can correct a question's full score and cell→points
  relations.  Every correction keeps an immutable, queryable history of the
  previous rule, and the old rule stays readable by its rule id.
* the teacher can request a **review round** for one question of one sheet.
  The round snapshots the original answer, the full score at that time and the
  automatic score.  Academic affairs adjudicates an integer score in
  ``[0, full_score]`` which becomes that question's actual score.
* at most one pending round per roll + question.  A question with a pending
  round blocks formal publication.
* if, after a round opened, an erratum changed either that question's full
  score or that original answer's automatic score, the earlier decision is
  void and an unfinished decision cannot take effect later — even if a later
  erratum restores the old rule.  The question is shown as needing a fresh
  review and must be reopened under the *current* rules.  Errata that only
  touch other answers of the same question leave this sheet's review valid.
* questions without a requested review are scored automatically under the
  current rule.

Publication:

* a batch is a set of rolls for this exam; every roll must be able to produce a
  formal score (no pending reviews, no missing confirmed issuance, no missing
  rule).
* a preparation batch may be filled across several calls while rules and
  reviews keep changing.
* a publication freezes, per publication number, the batch's students and
  rolls, itemised and total scores, and the rules and review decisions used.
* publishing is **strict by default**: every roll is re-derived from the
  current basis and must match the prepared basis exactly.  Any effective,
  relevant change since preparation causes ``PublicationBasisChanged`` and the
  publication is refused instead of silently mixing bases.  With
  ``require_stable=False`` (``--allow-changed-basis``) the current basis is
  used consistently for the whole batch and the readiness re-check still runs
  under one lock, so a mixed-basis batch can never be produced.
* corrections and reviews unrelated to the batch are ignored and never block.
* snapshots are inert durable rows: after a restart previous publication
  numbers remain queryable, while unpublished batch parts stay invisible.

All integers are Python ints/``sqlite3`` INTEGER; no floats are used for scores.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

from .distribution.academy import Academy
from .distribution.errors import (
    AnswerSheetConflict,
    BatchAlreadyPublished,
    DuplicatePublication,
    GradingValidationError,
    IssuanceLinkConflict,
    IssuanceNotConfirmed,
    PublicationBasisChanged,
    PublicationCorrupt,
    PublicationNotFound,
    PublicationNotReady,
    QuestionPendingReview,
    ReviewAlreadyDecided,
    ReviewAlreadyPending,
    ReviewNeedsReopen,
    ReviewNotFound,
    RuleAlreadyExists,
    RuleNotFound,
    UnknownQuestion,
)
from .model import canonical_json, now_iso

# Review round states.
ROUND_PENDING = "PENDING"      # waiting for academic-affairs adjudication
ROUND_DECIDED = "DECIDED"      # adjudicated; usable as the actual score
ROUND_VOID = "VOIDED"          # an erratum invalidated it
ROUND_SUPERSEDED = "SUPERSEDED"  # reopened; replaced by a newer round

# Batch states.
BATCH_PREPARING = "PREPARING"
BATCH_PUBLISHED = "PUBLISHED"

_LABELS = {
    ROUND_PENDING: "待裁定",
    ROUND_DECIDED: "已裁定",
    ROUND_VOID: "已作废，待重新复核",
    ROUND_SUPERSEDED: "已被新一轮复核取代",
}


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _checksum(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


GRADING_SCHEMA = """
CREATE TABLE IF NOT EXISTS exam_questions (
    question_no TEXT PRIMARY KEY,
    full_score INTEGER NOT NULL,
    ordinal INTEGER NOT NULL UNIQUE,
    registered_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS answer_sheets (
    roll_no TEXT PRIMARY KEY,
    exam_id TEXT NOT NULL,
    answers_json TEXT NOT NULL,
    answer_checksum TEXT NOT NULL,
    registered_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS score_rules (
    rule_id TEXT PRIMARY KEY,
    exam_id TEXT NOT NULL,
    issue_no TEXT NOT NULL,
    map_edition_id TEXT NOT NULL,
    version_no INTEGER NOT NULL,
    supersedes_rule_id TEXT,
    full_scores_json TEXT NOT NULL,
    mappings_json TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(exam_id, issue_no, map_edition_id, version_no)
);
CREATE TABLE IF NOT EXISTS review_rounds (
    round_id TEXT PRIMARY KEY,
    exam_id TEXT NOT NULL,
    roll_no TEXT NOT NULL,
    question_no TEXT NOT NULL,
    round_no INTEGER NOT NULL,
    status TEXT NOT NULL,
    status_reason TEXT NOT NULL DEFAULT '',
    issue_no TEXT NOT NULL,
    map_edition_id TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    auto_score INTEGER NOT NULL,
    full_score INTEGER NOT NULL,
    cell_no TEXT,
    voided_at TEXT,
    voided_by_erratum_id TEXT,
    voided_basis_json TEXT,
    decided_score INTEGER,
    decided_by TEXT,
    decided_note TEXT NOT NULL DEFAULT '',
    decided_at TEXT,
    superseded_by_round_id TEXT,
    reopened_from_round_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(exam_id, roll_no, question_no, round_no)
);
CREATE TABLE IF NOT EXISTS errata (
    erratum_id TEXT PRIMARY KEY,
    exam_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    issue_no TEXT NOT NULL,
    map_edition_id TEXT NOT NULL,
    active_rule_id TEXT NOT NULL,
    supersedes_rule_id TEXT,
    old_rule_id TEXT NOT NULL,
    new_rule_id TEXT NOT NULL,
    changed_question_nos_json TEXT NOT NULL,
    old_full_scores_json TEXT NOT NULL,
    new_full_scores_json TEXT NOT NULL,
    old_mappings_json TEXT NOT NULL,
    new_mappings_json TEXT NOT NULL,
    changed_cells_json TEXT NOT NULL,
    affected_sheets_json TEXT NOT NULL,
    voided_round_ids_json TEXT NOT NULL,
    author TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(exam_id, seq)
);
CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    exam_id TEXT NOT NULL,
    publication_no TEXT UNIQUE,
    status TEXT NOT NULL,
    -- The batch's frozen basis captured when the LAST prepare call finished;
    -- every extension re-bases the WHOLE batch at that single moment.
    prepared_basis_json TEXT NOT NULL,
    rolls_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    strict_published INTEGER
);
CREATE TABLE IF NOT EXISTS publications (
    publication_no TEXT PRIMARY KEY,
    exam_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    rolls_json TEXT NOT NULL,
    students_json TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    totals_json TEXT NOT NULL,
    checksum TEXT NOT NULL
);
"""


class GradingService:
    """Durable grading / erratum / review / publication service."""

    def __init__(self, academy_dir: Path | str, *, academy: Academy | None = None) -> None:
        self.academy_dir = Path(academy_dir)
        self._owns_academy = academy is None
        self.academy = academy or Academy.open(self.academy_dir)
        self.db_path = self.academy_dir / "grading.db"
        self._lock = threading.RLock()
        self._conn = self._connect()

    @classmethod
    def open(cls, academy_dir: Path | str) -> "GradingService":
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
        conn.executescript(GRADING_SCHEMA)
        return conn

    def close(self) -> None:
        with self._lock:
            self._conn.close()
        if self._owns_academy:
            self.academy.close()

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

    def _tx(self) -> "GradingService._Tx":
        return GradingService._Tx(self._conn)

    @property
    def exam_id(self) -> str:
        return self.academy.exam_id

    # ---------------------------------------------------- question catalog

    def register_questions(
        self,
        questions: Iterable[dict[str, Any]] | Iterable[str],
    ) -> list[dict[str, Any]]:
        """Register the fixed question catalog (question number + full score).

        Accepted form: ``[{"question_no": "Q1", "full_score": 10}, ...]`` or a
        bare ordered list of question numbers.  Re-registering the same question
        with the same full score is a no-op; any change must go through an
        erratum for the relevant print issue so the old rule stays queryable.
        """
        normalized: list[dict[str, Any]] = []
        for item in questions:
            if isinstance(item, str):
                normalized.append({"question_no": item, "full_score": 0})
            else:
                normalized.append(
                    {
                        "question_no": str(item["question_no"]),
                        "full_score": int(item["full_score"]),
                    }
                )
        if not normalized:
            raise GradingValidationError("at least one question is required")
        for item in normalized:
            if not item["question_no"]:
                raise GradingValidationError("question_no must be non-empty")
            if item["full_score"] < 0:
                raise GradingValidationError(
                    f"question {item['question_no']} has negative full score"
                )
        with self._lock, self._tx() as conn:
            existing = {
                row["question_no"]: row
                for row in conn.execute("SELECT * FROM exam_questions").fetchall()
            }
            known = existing
            for item in normalized:
                q = item["question_no"]
                if q in known:
                    if int(known[q]["full_score"]) != item["full_score"]:
                        raise GradingValidationError(
                            f"question {q} already registered with full score "
                            f"{known[q]['full_score']}; correct rules through "
                            "an erratum instead"
                        )
                    continue
                ordinal = conn.execute(
                    "SELECT COALESCE(MAX(ordinal), -1) + 1 AS n FROM exam_questions"
                ).fetchone()["n"]
                conn.execute(
                    "INSERT INTO exam_questions(question_no, full_score, ordinal, registered_at) "
                    "VALUES (?, ?, ?, ?)",
                    (q, item["full_score"], ordinal, now_iso()),
                )
                item["ordinal"] = ordinal
            return self._questions_view(conn)

    def questions(self) -> list[dict[str, Any]]:
        return self._questions_view(self._conn)

    @staticmethod
    def _questions_view(conn: sqlite3.Connection) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT question_no, full_score, ordinal, registered_at "
                "FROM exam_questions ORDER BY ordinal"
            ).fetchall()
        ]

    def _require_question(self, conn: sqlite3.Connection, question_no: str) -> int:
        row = conn.execute(
            "SELECT full_score FROM exam_questions WHERE question_no=?", (question_no,)
        ).fetchone()
        if row is None:
            raise UnknownQuestion(f"question {question_no!r} is not registered")
        return int(row["full_score"])

    # -------------------------------------------------------- answer sheets

    @staticmethod
    def _normalise_answers(
        conn: sqlite3.Connection, answers: dict[str, Any],
    ) -> dict[str, str | None]:
        """Validate cell numbers; a blank answer is simply omitted.

        ``None`` / empty string mean "no answer"; they are stored as absence
        rather than a distinct value so that re-submitting the same sheet with
        an explicitly blank question is recognised as the same original sheet.
        """
        normalised: dict[str, str] = {}
        for question_no, cell_no in answers.items():
            question_no = str(question_no)
            if cell_no is None:
                continue
            if not isinstance(cell_no, str):
                raise GradingValidationError(
                    f"answer for {question_no} must be a cell-number string or blank"
                )
            cell_no = cell_no.strip()
            if not cell_no:
                continue
            normalised[question_no] = cell_no
        for question_no in normalised:
            # Blank answers are allowed for a registered question.
            if not conn.execute(
                "SELECT 1 FROM exam_questions WHERE question_no=?", (question_no,)
            ).fetchone():
                raise UnknownQuestion(f"answer names unknown question {question_no!r}")
        return normalised

    def register_answer_sheet(
        self, *, roll_no: str, answers: dict[str, Any], caller_ref: str | None = None,
    ) -> dict[str, Any]:
        """Register the original answer sheet of a roll exactly once.

        Blank answers are allowed (``None``/``""`` are stored as "no answer").
        Re-submitting exactly the same original sheet (same content, regardless
        of caller reference) returns the already stored registration with
        ``replayed=True``; a different sheet for the same roll is rejected.
        ``caller_ref`` is only a bookkeeping key, never required for replay.
        """
        if not roll_no:
            raise GradingValidationError("roll_no is required")
        if not isinstance(answers, dict):
            raise GradingValidationError("answers must be an object of question -> cell")
        with self._lock, self._tx() as conn:
            # Unknown question numbers must be rejected even when the answer
            # itself is blank and therefore omitted from the stored sheet.
            for question_no in answers:
                self._require_question(conn, str(question_no))
            normalised = self._normalise_answers(conn, answers)
            answer_checksum = _checksum(normalised)
            row = conn.execute(
                "SELECT * FROM answer_sheets WHERE roll_no=?", (roll_no,)
            ).fetchone()
            if row is not None:
                if row["answer_checksum"] != answer_checksum:
                    raise AnswerSheetConflict(
                        f"roll {roll_no!r} already has a different original answer sheet; "
                        "the sheet of a roll is registered exactly once"
                    )
                return {
                    "roll_no": roll_no,
                    "registered": True,
                    "replayed": True,
                    "exam_id": row["exam_id"],
                    "answers": json.loads(row["answers_json"]),
                    "answer_checksum": row["answer_checksum"],
                    "registered_at": row["registered_at"],
                }
            now = now_iso()
            conn.execute(
                "INSERT INTO answer_sheets(roll_no, exam_id, answers_json, answer_checksum, registered_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (roll_no, self.exam_id, canonical_json(normalised), answer_checksum, now),
            )
            return {
                "roll_no": roll_no,
                "registered": True,
                "replayed": False,
                "exam_id": self.exam_id,
                "answers": normalised,
                "answer_checksum": answer_checksum,
                "registered_at": now,
            }

    def answer_sheet(self, roll_no: str) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT * FROM answer_sheets WHERE roll_no=?", (roll_no,)
        ).fetchone()
        if row is None:
            raise GradingValidationError(f"roll {roll_no!r} has no registered answer sheet")
        return {
            "roll_no": row["roll_no"],
            "exam_id": row["exam_id"],
            "answers": json.loads(row["answers_json"]),
            "answer_checksum": row["answer_checksum"],
            "registered_at": row["registered_at"],
        }

    # ------------------------------------------------------------- rules

    def create_rule(
        self,
        *,
        exam_id: str | None = None,
        issue_no: str,
        map_edition_id: str,
        full_scores: dict[str, int] | None = None,
        mappings: dict[str, str | int | None] | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Create the initial rule set for one print issue + pinned map edition.

        If ``full_scores`` is omitted, the catalog full scores are used.  If the
        catalog was registered without scores (bare question numbers) the rule
        must supply integer full scores for every question.  Cells may be given
        as ``{question: {"cell": points}}`` or ``{question: "cell"}`` (the latter
        means the cell earns the question's full score).
        """
        _ = exam_id  # accepted for compatibility; the bound exam always applies
        with self._lock, self._tx() as conn:
            catalog = self._catalog_scores(conn)
            if not catalog:
                raise GradingValidationError("register the question catalog first")
            resolved_scores = self._validate_full_scores(conn, catalog, full_scores or {})
            resolved_mapping = self._validate_mapping(
                conn, resolved_scores, mappings or {}
            )
            existing = conn.execute(
                "SELECT rule_id FROM score_rules WHERE exam_id=? AND issue_no=? "
                "AND map_edition_id=? ORDER BY version_no DESC LIMIT 1",
                (self.exam_id, issue_no, map_edition_id),
            ).fetchone()
            if existing is not None:
                raise RuleAlreadyExists(
                    f"rule set for issue {issue_no!r} / edition {map_edition_id!r} "
                    "already exists; use a rule correction"
                )
            now = now_iso()
            rule_id = f"RULE-{issue_no}-{map_edition_id}-v1"
            conn.execute(
                "INSERT INTO score_rules(rule_id, exam_id, issue_no, map_edition_id, version_no, "
                "supersedes_rule_id, full_scores_json, mappings_json, note, created_at) "
                "VALUES (?, ?, ?, ?, 1, NULL, ?, ?, ?, ?)",
                (
                    rule_id, self.exam_id, issue_no, map_edition_id,
                    canonical_json(resolved_scores), canonical_json(resolved_mapping),
                    note, now,
                ),
            )
        return self.rule_view(rule_id)

    def correct_rule(
        self,
        *,
        exam_id: str | None = None,
        issue_no: str,
        map_edition_id: str,
        full_scores: dict[str, int] | None = None,
        mappings: dict[str, dict[str, Any] | None] | None = None,
        note: str = "",
        author: str = "academic-affairs",
    ) -> dict[str, Any]:
        """Correct the current rule; the old rule stays queryable by rule id.

        ``full_scores`` are merged over the current values.  ``mappings`` keys
        are question numbers; their value replaces that question's whole
        cell→points table (``None`` or ``{}`` clears it).  A correction can
        change any question's full score or any cell's points.  Affected review
        rounds are re-evaluated at once (see the module docstring for the
        "even if later restored" rule).
        """
        _ = exam_id
        with self._lock, self._tx() as conn:
            current = self._active_rule_row(conn, issue_no, map_edition_id)
            if current is None:
                raise RuleNotFound(
                    f"no rule exists for issue {issue_no!r} / edition {map_edition_id!r}; "
                    "create it first"
                )
            old_scores = json.loads(current["full_scores_json"])
            old_mapping = json.loads(current["mappings_json"])
            new_scores_input = dict(old_scores)
            if full_scores:
                for q, score in full_scores.items():
                    q = str(q)
                    self._require_question(conn, q)
                    if not _is_int(score) or score < 0:
                        raise GradingValidationError(
                            f"full score for {q} must be a non-negative integer"
                        )
                    new_scores_input[q] = int(score)
            new_mapping_input = dict(old_mapping)
            if mappings:
                for q, cells in mappings.items():
                    q = str(q)
                    self._require_question(conn, q)
                    new_mapping_input[q] = cells
            resolved_mapping = self._validate_mapping(conn, new_scores_input, new_mapping_input)

            changed_questions = sorted(
                q for q in new_scores_input
                if int(old_scores.get(q, 0)) != int(new_scores_input[q])
            )
            changed_cells: dict[str, list[str]] = {}
            for q in new_mapping_input:
                before = old_mapping.get(q, {})
                after = resolved_mapping.get(q, {})
                diff_cells = sorted(
                    cell for cell in set(before) | set(after)
                    if int(before.get(cell, 0)) != int(after.get(cell, 0))
                )
                if diff_cells:
                    changed_cells[q] = diff_cells

            if not changed_questions and not changed_cells:
                raise GradingValidationError("rule correction changes nothing")
            # A full-score change must keep every existing cell's points
            # within the new bound; re-validate the merged, resolved mapping.
            resolved_mapping = self._validate_mapping(
                conn, new_scores_input, resolved_mapping
            )

            rule = {
                "rule_id": current["rule_id"],
                "full_scores": new_scores_input,
                "mappings": resolved_mapping,
            }
            old_rule = {
                "rule_id": current["rule_id"],
                "full_scores": old_scores,
                "mappings": old_mapping,
            }
            now = now_iso()
            seq = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM errata WHERE exam_id=?",
                (self.exam_id,),
            ).fetchone()["n"]
            new_rule_id = (
                f"RULE-{issue_no}-{map_edition_id}-v{int(current['version_no']) + 1}"
            )
            conn.execute(
                "INSERT INTO score_rules(rule_id, exam_id, issue_no, map_edition_id, version_no, "
                "supersedes_rule_id, full_scores_json, mappings_json, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    new_rule_id, self.exam_id, issue_no, map_edition_id,
                    int(current["version_no"]) + 1, current["rule_id"],
                    canonical_json(new_scores_input), canonical_json(resolved_mapping),
                    note, now,
                ),
            )

            erratum_id = f"ERR-{seq:04d}"
            voided_round_ids: list[str] = []
            impacted_sheets: list[str] = []
            snapshot_basis = {
                "full_scores": new_scores_input,
                "mappings": resolved_mapping,
                "erratum_id": erratum_id,
            }
            for round_row in conn.execute(
                "SELECT * FROM review_rounds WHERE exam_id=? AND issue_no=? AND map_edition_id=? "
                "AND status IN (?, ?)",
                (self.exam_id, issue_no, map_edition_id, ROUND_PENDING, ROUND_DECIDED),
            ).fetchall():
                if self._round_voided_by_change(
                    round_row, old_rule, rule, changed_cells
                ):
                    conn.execute(
                        "UPDATE review_rounds SET status=?, status_reason=?, voided_at=?, "
                        "voided_by_erratum_id=?, voided_basis_json=?, updated_at=? WHERE round_id=?",
                        (
                            ROUND_VOID,
                            "勘误改变该题满分或该原答案的自动得分，裁定不可用，须重新复核",
                            now,
                            erratum_id,
                            canonical_json(snapshot_basis),
                            now,
                            round_row["round_id"],
                        ),
                    )
                    voided_round_ids.append(round_row["round_id"])
                    if round_row["roll_no"] not in impacted_sheets:
                        impacted_sheets.append(round_row["roll_no"])

            conn.execute(
                "INSERT INTO errata(erratum_id, exam_id, seq, issue_no, map_edition_id, "
                "active_rule_id, supersedes_rule_id, old_rule_id, new_rule_id, "
                "changed_question_nos_json, old_full_scores_json, new_full_scores_json, "
                "old_mappings_json, new_mappings_json, changed_cells_json, "
                "affected_sheets_json, voided_round_ids_json, author, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    erratum_id, self.exam_id, seq, issue_no, map_edition_id,
                    new_rule_id, current["rule_id"], current["rule_id"], new_rule_id,
                    canonical_json(
                        sorted(set(changed_questions) | set(changed_cells))
                    ),
                    canonical_json(old_scores), canonical_json(new_scores_input),
                    canonical_json(old_mapping), canonical_json(resolved_mapping),
                    canonical_json(changed_cells),
                    canonical_json(sorted(impacted_sheets)),
                    canonical_json(sorted(voided_round_ids)),
                    author, note, now,
                ),
            )
        return {
            "erratum": self.erratum_view(erratum_id),
            "rule": self.rule_view(new_rule_id),
            "old_rule_id": current["rule_id"],
        }

    # -------------------------------------------------------- rule internals

    @staticmethod
    def _catalog_scores(conn: sqlite3.Connection) -> dict[str, int]:
        return {
            row["question_no"]: int(row["full_score"])
            for row in conn.execute("SELECT question_no, full_score FROM exam_questions")
        }

    def _validate_full_scores(
        self,
        conn: sqlite3.Connection,
        catalog: dict[str, int],
        full_scores: dict[str, int],
    ) -> dict[str, int]:
        resolved: dict[str, int] = {}
        for q, catalog_score in catalog.items():
            if catalog_score == 0:
                # Catalog registered without a score: the rule defines it.
                value = full_scores.get(q, 0)
            else:
                if q in full_scores and int(full_scores[q]) != catalog_score:
                    raise GradingValidationError(
                        f"full score for {q} must match the question catalog "
                        f"({catalog_score}); correct the rule to change it"
                    )
                value = catalog_score
            if not _is_int(value) or value < 0:
                raise GradingValidationError(
                    f"full score for {q} must be a non-negative integer"
                )
            resolved[q] = int(value)
        unknown = set(full_scores) - set(catalog)
        if unknown:
            raise UnknownQuestion(f"unknown questions: {sorted(unknown)}")
        return resolved

    def _validate_mapping(
        self,
        conn: sqlite3.Connection,
        full_scores: dict[str, int],
        mappings: dict[str, dict[str, int]],
    ) -> dict[str, dict[str, int]]:
        resolved: dict[str, dict[str, int]] = {}
        for q, cells in mappings.items():
            q = str(q)
            if q not in full_scores:
                self._require_question(conn, q)
                full_scores[q] = int(
                    conn.execute(
                        "SELECT full_score FROM exam_questions WHERE question_no=?", (q,)
                    ).fetchone()["full_score"]
                )
            if cells is None:
                cells = {}
            if isinstance(cells, (str, int)) and not isinstance(cells, bool):
                # Shorthand: this one cell earns the question's full score.
                cells = {str(cells): cap}
            if not isinstance(cells, dict):
                raise GradingValidationError(f"mapping for {q} must be an object")
            cap = int(full_scores[q])
            cleaned: dict[str, int] = {}
            for cell, score in cells.items():
                cell = str(cell)
                if not cell:
                    raise GradingValidationError(f"empty cell number in mapping for {q}")
                if not _is_int(score) or score < 0 or score > cap:
                    raise GradingValidationError(
                        f"points for question {q} cell {cell!r} must be an integer "
                        f"between 0 and {cap}"
                    )
                cleaned[cell] = int(score)
            resolved[q] = dict(sorted(cleaned.items()))
        return resolved

    @staticmethod
    def _cell_points(rule: dict[str, Any], q: str, cell_no: str | None) -> int:
        if cell_no is None:
            return 0
        return int(rule["mappings"].get(q, {}).get(cell_no, 0))

    @staticmethod
    def _exact_answer_changed(
        q: str,
        cell_no: str | None,
        old_rule: dict[str, Any],
        new_rule: dict[str, Any],
    ) -> bool:
        """Did this answer's *automatic* score change between the two rules?"""
        if cell_no is None:
            return False  # A blank answer always scores zero; no change.
        return GradingService._cell_points(old_rule, q, cell_no) != (
            GradingService._cell_points(new_rule, q, cell_no)
        )

    def _round_voided_by_change(
        self,
        round_row: sqlite3.Row,
        old_rule: dict[str, Any],
        new_rule: dict[str, Any],
        changed_cells: dict[str, list[str]],
    ) -> bool:
        """An erratum voids a round iff it changed the question's full score or
        the automatic score of *that* original answer (even if later restored).

        Changes to other answers of the same question, or to questions without a
        round, deliberately leave this round alone.
        """
        q = round_row["question_no"]
        if int(old_rule["full_scores"].get(q, 0)) != int(new_rule["full_scores"].get(q, 0)):
            return True
        if q not in changed_cells:
            return False
        return self._exact_answer_changed(
            q, round_row["cell_no"], old_rule, new_rule
        )

    # ------------------------------------------------------------- reviews

    def request_review(
        self, *, roll_no: str, question_no: str, requested_by: str = "teacher",
    ) -> dict[str, Any]:
        """Open a review round, snapshotting answer/full score/automatic score."""
        with self._lock, self._tx() as conn:
            sheet = conn.execute(
                "SELECT * FROM answer_sheets WHERE roll_no=?", (roll_no,)
            ).fetchone()
            if sheet is None:
                raise GradingValidationError(
                    f"roll {roll_no!r} has no registered answer sheet"
                )
            self._require_question(conn, question_no)
            answers = json.loads(sheet["answers_json"])
            confirmed = self.academy.confirmed_issuance(roll_no)
            if confirmed is None:
                raise IssuanceNotConfirmed(
                    f"roll {roll_no!r} is not yet confirmed as issued to a student"
                )
            rule = self._active_rule_row(
                conn, confirmed["issue_no"], confirmed["map_edition_id"]
            )
            if rule is None:
                raise RuleNotFound(
                    f"no scoring rule for issue {confirmed['issue_no']!r} / "
                    f"edition {confirmed['map_edition_id']!r}"
                )
            existing_rounds = conn.execute(
                "SELECT * FROM review_rounds WHERE exam_id=? AND roll_no=? AND question_no=? "
                "ORDER BY round_no",
                (self.exam_id, roll_no, question_no),
            ).fetchall()
            for row in existing_rounds:
                if row["status"] == ROUND_PENDING:
                    raise ReviewAlreadyPending(
                        f"roll {roll_no!r} question {question_no} already has a pending review "
                        f"({row['round_id']})"
                    )
                if row["status"] == ROUND_DECIDED:
                    raise ReviewAlreadyDecided(
                        f"roll {roll_no!r} question {question_no} already has a valid decision "
                        f"({row['round_id']})"
                    )
            round_no = int(existing_rounds[-1]["round_no"]) + 1 if existing_rounds else 1
            reopened_from = next(
                (
                    row["round_id"]
                    for row in reversed(existing_rounds)
                    if row["status"] == ROUND_VOID
                ),
                None,
            )
            cell_no = answers.get(question_no)
            rule_full_scores = json.loads(rule["full_scores_json"])
            rule_mappings = json.loads(rule["mappings_json"])
            snapshot = {
                "answers": answers,
                "cell_no": cell_no,
                "full_score": int(rule_full_scores[question_no]),
                "mappings": rule_mappings,
                "rule_id": rule["rule_id"],
                "issue_no": rule["issue_no"],
                "map_edition_id": rule["map_edition_id"],
                "requested_by": requested_by,
            }
            auto_score = self._auto_score_for(
                question_no, cell_no, rule_mappings, snapshot["full_score"]
            )
            now = now_iso()
            round_id = f"RVW-{roll_no}-{question_no}-r{round_no}"
            conn.execute(
                "INSERT INTO review_rounds(round_id, exam_id, roll_no, question_no, round_no, "
                "status, issue_no, map_edition_id, rule_id, snapshot_json, auto_score, "
                "full_score, cell_no, reopened_from_round_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    round_id, self.exam_id, roll_no, question_no, round_no,
                    ROUND_PENDING, snapshot["issue_no"], snapshot["map_edition_id"],
                    snapshot["rule_id"], canonical_json(snapshot), auto_score,
                    snapshot["full_score"], cell_no, reopened_from, now, now,
                ),
            )
            conn.execute(
                "UPDATE review_rounds SET status=?, status_reason=?, "
                "superseded_by_round_id=?, updated_at=? "
                "WHERE exam_id=? AND roll_no=? AND question_no=? AND status=?",
                (
                    ROUND_SUPERSEDED,
                    f"由第 {round_no} 轮复核重新开启取代",
                    round_id, now,
                    self.exam_id, roll_no, question_no, ROUND_VOID,
                ),
            )
        return self.review_view(round_id)

    def reopen_review(
        self, *, roll_no: str, question_no: str, requested_by: str = "teacher",
    ) -> dict[str, Any]:
        """Reopen the question of a sheet under the *current* rule.

        Allowed only when the previous round was voided by an erratum (or when
        no round exists).  A pending round must be decided or left alone, and a
        valid decision cannot be reopened.
        """
        rounds = self._conn.execute(
            "SELECT * FROM review_rounds WHERE exam_id=? AND roll_no=? AND question_no=? "
            "ORDER BY round_no",
            (self.exam_id, roll_no, question_no),
        ).fetchall()
        has_pending = any(row["status"] == ROUND_PENDING for row in rounds)
        has_decided = any(row["status"] == ROUND_DECIDED for row in rounds)
        has_voided = any(row["status"] == ROUND_VOID for row in rounds)
        if has_decided:
            raise ReviewAlreadyDecided(
                f"roll {roll_no!r} question {question_no} already has a valid decision"
            )
        if has_pending:
            raise ReviewAlreadyPending(
                f"roll {roll_no!r} question {question_no} still has a pending review"
            )
        if not has_voided:
            raise ReviewNotFound(
                f"roll {roll_no!r} question {question_no} has no voided review to reopen"
            )
        return self.request_review(
            roll_no=roll_no, question_no=question_no, requested_by=requested_by
        )

    def decide_review(
        self,
        *,
        round_id: str,
        score: int,
        decided_by: str,
        note: str = "",
    ) -> dict[str, Any]:
        """Adjudicate the actual score for this round's question."""
        with self._lock, self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM review_rounds WHERE round_id=?", (round_id,)
            ).fetchone()
            if row is None:
                raise ReviewNotFound(f"no review round {round_id!r}")
            if row["status"] == ROUND_VOID:
                raise ReviewNeedsReopen(
                    f"review {round_id} was voided by erratum {row['voided_by_erratum_id']}; "
                    "reopen it under the current rule and decide the new round"
                )
            if row["status"] == ROUND_DECIDED:
                raise ReviewAlreadyDecided(f"review {round_id} is already decided")
            if row["status"] != ROUND_PENDING:
                raise ReviewNeedsReopen(f"review {round_id} is no longer pending")
            if not _is_int(score) or score < 0 or score > int(row["full_score"]):
                raise GradingValidationError(
                    f"review score must be an integer between 0 and {row['full_score']}"
                )
            now = now_iso()
            conn.execute(
                "UPDATE review_rounds SET status=?, decided_score=?, decided_by=?, "
                "decided_note=?, decided_at=?, updated_at=? WHERE round_id=?",
                (ROUND_DECIDED, int(score), decided_by, note, now, now, round_id),
            )
        return self.review_view(round_id)

    def review_view(self, round_id: str) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT * FROM review_rounds WHERE round_id=?", (round_id,)
        ).fetchone()
        if row is None:
            raise ReviewNotFound(f"no review round {round_id!r}")
        snap = json.loads(row["snapshot_json"])
        return {
            "round_id": row["round_id"],
            "roll_no": row["roll_no"],
            "question_no": row["question_no"],
            "round_no": row["round_no"],
            "status": row["status"],
            "status_label": _LABELS.get(row["status"], row["status"]),
            "status_reason": row["status_reason"],
            "issue_no": row["issue_no"],
            "map_edition_id": row["map_edition_id"],
            "rule_id": row["rule_id"],
            "original_answer": snap["answers"].get(row["question_no"]),
            "answer_snapshot": snap["answers"],
            "full_score": row["full_score"],
            "automatic_score": row["auto_score"],
            "decided_score": row["decided_score"],
            "decided_by": row["decided_by"],
            "decided_note": row["decided_note"],
            "decided_at": row["decided_at"],
            "voided_at": row["voided_at"],
            "voided_by_erratum_id": row["voided_by_erratum_id"],
            "superseded_by_round_id": row["superseded_by_round_id"],
            "reopened_from_round_id": row["reopened_from_round_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def reviews_for(self, roll_no: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT round_id FROM review_rounds WHERE roll_no=? ORDER BY question_no, round_no",
            (roll_no,),
        ).fetchall()
        return [self.review_view(row["round_id"]) for row in rows]

    # ------------------------------------------------------------ rule view

    def active_rule(self, issue_no: str, map_edition_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._active_rule_row(self._conn, issue_no, map_edition_id)
        if row is None:
            raise RuleNotFound(
                f"no rule for issue {issue_no!r} / edition {map_edition_id!r}"
            )
        return self._rule_row_view(row)

    def rule_view(self, rule_id: str) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT * FROM score_rules WHERE rule_id=?", (rule_id,)
        ).fetchone()
        if row is None:
            raise RuleNotFound(f"no rule {rule_id!r}")
        return self._rule_row_view(row)

    def rules_for(self, issue_no: str, map_edition_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM score_rules WHERE exam_id=? AND issue_no=? AND map_edition_id=? "
            "ORDER BY version_no",
            (self.exam_id, issue_no, map_edition_id),
        ).fetchall()
        return [self._rule_row_view(row) for row in rows]

    @staticmethod
    def _rule_row_view(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "rule_id": row["rule_id"],
            "exam_id": row["exam_id"],
            "issue_no": row["issue_no"],
            "map_edition_id": row["map_edition_id"],
            "version_no": row["version_no"],
            "supersedes_rule_id": row["supersedes_rule_id"],
            "full_scores": json.loads(row["full_scores_json"]),
            "mappings": json.loads(row["mappings_json"]),
            "note": row["note"],
            "created_at": row["created_at"],
            "active": False,
        }

    def _active_rule_row(
        self, conn: sqlite3.Connection, issue_no: str, map_edition_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM score_rules WHERE exam_id=? AND issue_no=? AND map_edition_id=? "
            "ORDER BY version_no DESC LIMIT 1",
            (self.exam_id, issue_no, map_edition_id),
        ).fetchone()

    def errata_for(
        self, issue_no: str | None = None, map_edition_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if issue_no is None:
            rows = self._conn.execute(
                "SELECT erratum_id FROM errata WHERE exam_id=? ORDER BY seq",
                (self.exam_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT erratum_id FROM errata WHERE exam_id=? AND issue_no=? "
                "AND map_edition_id=? ORDER BY seq",
                (self.exam_id, issue_no, map_edition_id),
            ).fetchall()
        return [self.erratum_view(row["erratum_id"]) for row in rows]

    def erratum_view(self, erratum_id: str) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT * FROM errata WHERE erratum_id=?", (erratum_id,)
        ).fetchone()
        if row is None:
            raise GradingValidationError(f"no erratum {erratum_id!r}")
        data = dict(row)
        for key in (
            "changed_question_nos_json", "old_full_scores_json", "new_full_scores_json",
            "old_mappings_json", "new_mappings_json", "changed_cells_json",
            "affected_sheets_json", "voided_round_ids_json",
        ):
            data[key.replace("_json", "")] = json.loads(data.pop(key))
        return data

    # ------------------------------------------------------- scoring core

    @staticmethod
    def _auto_score_for(
        question_no: str,
        cell_no: str | None,
        mappings: dict[str, dict[str, int]],
        full_score: int,
    ) -> int:
        if cell_no is None:
            return 0
        score = int(mappings.get(question_no, {}).get(cell_no, 0))
        if score < 0:
            return 0
        if score > int(full_score):
            return int(full_score)
        return score

    def _evaluate_sheet(
        self,
        conn: sqlite3.Connection,
        roll_no: str,
        *,
        require_formal: bool,
    ) -> dict[str, Any]:
        """Derive the item-level grading basis for one roll under current rules."""
        sheet = conn.execute(
            "SELECT * FROM answer_sheets WHERE roll_no=?", (roll_no,)
        ).fetchone()
        if sheet is None:
            raise PublicationNotReady(f"roll {roll_no!r} has no registered answer sheet")
        confirmed = self.academy.confirmed_issuance(roll_no)
        if confirmed is None:
            raise PublicationNotReady(
                f"roll {roll_no!r} has no confirmed issuance; cannot produce formal score"
            )
        issue_no = confirmed["issue_no"]
        map_edition_id = confirmed["map_edition_id"]
        rule = self._active_rule_row(conn, issue_no, map_edition_id)
        if rule is None:
            raise PublicationNotReady(
                f"roll {roll_no!r}: no scoring rule for issue {issue_no!r} / "
                f"edition {map_edition_id!r}"
            )
        full_scores = json.loads(rule["full_scores_json"])
        mappings = json.loads(rule["mappings_json"])
        answers = json.loads(sheet["answers_json"])

        rounds = conn.execute(
            "SELECT * FROM review_rounds WHERE exam_id=? AND roll_no=? ORDER BY question_no, round_no",
            (self.exam_id, roll_no),
        ).fetchall()
        latest: dict[str, sqlite3.Row] = {}
        for row in rounds:
            latest[row["question_no"]] = row

        pending_questions = sorted(
            q
            for q, row in latest.items()
            if row["status"] in (ROUND_PENDING, ROUND_VOID)
        )
        if require_formal and pending_questions:
            raise QuestionPendingReview(
                f"roll {roll_no!r} question(s) {pending_questions} still await review; "
                "formal result cannot be published"
            )

        items: list[dict[str, Any]] = []
        subtotal = 0
        for q_row in conn.execute(
            "SELECT question_no, ordinal FROM exam_questions ORDER BY ordinal"
        ).fetchall():
            q = q_row["question_no"]
            if q not in full_scores:
                raise PublicationNotReady(
                    f"rule {rule['rule_id']} has no full score for question {q}"
                )
            full = int(full_scores[q])
            cell_no = answers.get(q)
            auto = self._auto_score_for(q, cell_no, mappings, full)
            source = "AUTO"
            round_row = latest.get(q)
            if round_row is not None and round_row["status"] == ROUND_DECIDED:
                actual = int(round_row["decided_score"])
                source = "REVIEW"
                round_id = round_row["round_id"]
            else:
                actual = auto
                round_id = round_row["round_id"] if round_row is not None else None
            subtotal += actual
            items.append(
                {
                    "question_no": q,
                    "question_full_score": full,
                    "answer_cell": cell_no,
                    "automatic_score": auto,
                    "actual_score": actual,
                    "source": source,
                    "round_id": round_id,
                    "round_status": round_row["status"] if round_row is not None else None,
                }
            )
        return {
            "roll_no": roll_no,
            "student_id": confirmed["student_id"],
            "issue_no": issue_no,
            "map_edition_id": map_edition_id,
            "rule_id": rule["rule_id"],
            "rule_version": int(rule["version_no"]),
            "answer_checksum": sheet["answer_checksum"],
            "items": items,
            "subtotal": subtotal,
            "total_score": subtotal,
            "item_max_total": sum(int(v) for v in full_scores.values()),
            "pending_review_questions": pending_questions,
            "basis_checksum": _checksum(
                {
                    # Only the *effective* inputs/outputs of this sheet are
                    # compared for publication stability.  A rule version
                    # change that does not alter any item of this batch (e.g.
                    # points for a cell nobody in this batch chose) is not a
                    # relevant change and must not block publication.  Review
                    # identity (round_id) is included: re-opening a round is a
                    # change of the basis even if it ends up with the same score.
                    "student_id": confirmed["student_id"],
                    "issue_no": issue_no,
                    "map_edition_id": map_edition_id,
                    "answer_checksum": sheet["answer_checksum"],
                    "items": [
                        {
                            "question_no": item["question_no"],
                            "question_full_score": item["question_full_score"],
                            "answer_cell": item["answer_cell"],
                            "automatic_score": item["automatic_score"],
                            "actual_score": item["actual_score"],
                            "source": item["source"],
                            "round_id": item["round_id"],
                        }
                        for item in items
                    ],
                    "total_score": subtotal,
                    "item_max_total": sum(int(v) for v in full_scores.values()),
                }
            ),
            "full_scores": full_scores,
            "mappings": mappings,
        }

    def grade_sheet(self, roll_no: str) -> dict[str, Any]:
        """Visible, non-formal scoring preview (allowed while reviews are pending)."""
        with self._lock:
            return self._evaluate_sheet(
                self._conn, roll_no, require_formal=False
            )

    # ----------------------------------------------------------- batches

    @staticmethod
    def _normalise_rolls(rolls: Iterable[str]) -> list[str]:
        result = [str(roll) for roll in rolls]
        if not result:
            raise GradingValidationError("a batch needs at least one roll number")
        if len(set(result)) != len(result):
            raise GradingValidationError("duplicate roll numbers in batch")
        return result

    def prepare_batch(
        self, *, rolls: Iterable[str], publication_no: str, batch_id: str | None = None,
    ) -> dict[str, Any]:
        """Create or extend a preparation batch; re-derives every roll now.

        The batch's prepared basis is replaced with the current basis.  Parts
        are kept in one durable row so a restart can continue it, but the batch
        is invisible to publication-number lookups until actually published.

        Extension is all-or-nothing: newly added rolls are evaluated first under
        the same lock as the persisted batch.  If any new roll cannot produce a
        formal score, nothing is written and the previously prepared part is
        untouched.
        """
        rolls_list = self._normalise_rolls(rolls)
        with self._lock, self._tx() as conn:
            existing = conn.execute(
                "SELECT * FROM batches WHERE batch_id=?", (batch_id,)
            ).fetchone() if batch_id else None
            if existing is not None:
                if existing["status"] != BATCH_PREPARING:
                    raise BatchAlreadyPublished(f"batch {batch_id!r} is already published")
                if existing["publication_no"] != publication_no:
                    raise DuplicatePublication(
                        f"batch {batch_id!r} is prepared for publication "
                        f"{existing['publication_no']!r}"
                    )
                merged = list(
                    dict.fromkeys(
                        json.loads(existing["rolls_json"]) + rolls_list
                    )
                )
            else:
                taken = conn.execute(
                    "SELECT 1 FROM batches WHERE publication_no=? OR batch_id=?",
                    (publication_no, batch_id),
                ).fetchone() if batch_id else conn.execute(
                    "SELECT 1 FROM batches WHERE publication_no=?", (publication_no,)
                ).fetchone()
                if taken is not None:
                    raise DuplicatePublication(
                        f"publication number {publication_no!r} already exists"
                    )
                merged = rolls_list
            # Evaluate the whole merged batch before writing anything.  This is
            # the "same moment" basis: preparation is serialised by the service
            # lock, so the persistent batch and the in-memory proposal agree.
            # Preparation is not a formal result, so it may include questions
            # still awaiting review (they block only *publishing*).  A roll with
            # no confirmed issuance / answer sheet / rule still fails here.
            evaluations = {
                roll_no: self._evaluate_sheet(conn, roll_no, require_formal=False)
                for roll_no in merged
            }
            prepared_basis = {
                "exam_id": self.exam_id,
                "rolls": {
                    roll_no: evaluation["basis_checksum"]
                    for roll_no, evaluation in evaluations.items()
                },
                "captured_at": now_iso(),
            }
            basis_checksum = _checksum(prepared_basis)
            now = now_iso()
            if existing is None:
                batch_id = batch_id or f"BATCH-{self.exam_id}-{_checksum(publication_no)[:8]}"
                conn.execute(
                    "INSERT INTO batches(batch_id, exam_id, publication_no, status, "
                    "prepared_basis_json, rolls_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        batch_id, self.exam_id, publication_no, BATCH_PREPARING,
                        canonical_json(prepared_basis), canonical_json(merged), now, now,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE batches SET prepared_basis_json=?, rolls_json=?, updated_at=? "
                    "WHERE batch_id=?",
                    (canonical_json(prepared_basis), canonical_json(merged), now, batch_id),
                )
            totals = {
                "roll_count": len(evaluations),
                "total_score": sum(e["total_score"] for e in evaluations.values()),
                "maximum_total": sum(e["item_max_total"] for e in evaluations.values()),
            }
        return {
            "batch_id": batch_id,
            "publication_no": publication_no,
            "status": BATCH_PREPARING,
            "rolls": merged,
            "basis_checksum": basis_checksum,
            "prepared_basis": prepared_basis,
            "totals": totals,
            "batch_checksum": _checksum(
                {
                    "batch_id": batch_id,
                    "publication_no": publication_no,
                    "prepared_basis": prepared_basis,
                }
            ),
            "prepared_sheets": evaluations,
            "visible_until_published": False,
        }

    def batch_view(self, batch_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
        if row is None:
            raise GradingValidationError(f"no batch {batch_id!r}")
        return {
            "batch_id": row["batch_id"],
            "publication_no": row["publication_no"],
            "status": row["status"],
            "rolls": json.loads(row["rolls_json"]),
            "prepared_basis": json.loads(row["prepared_basis_json"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "visible_until_published": row["status"] != BATCH_PREPARING,
        }

    def _recheck_batch(
        self, conn: sqlite3.Connection, batch_row: sqlite3.Row
    ) -> tuple[dict[str, dict[str, Any]], bool, list[dict[str, Any]]]:
        """Re-derive every roll; return evaluations, stability, changed rolls."""
        prepared = json.loads(batch_row["prepared_basis_json"])
        rolls = json.loads(batch_row["rolls_json"])
        # Formal readiness is checked first: a pending/voided review or a
        # missing confirmed issuance is a "not ready" refusal, not a basis
        # change, so callers get the precise reason.
        for roll_no in rolls:
            self._evaluate_sheet(conn, roll_no, require_formal=True)
        current = {
            roll_no: self._evaluate_sheet(conn, roll_no, require_formal=False)
            for roll_no in rolls
        }
        changed = []
        for roll_no, evaluation in current.items():
            if prepared["rolls"].get(roll_no) != evaluation["basis_checksum"]:
                changed.append(
                    {
                        "roll_no": roll_no,
                        "prepared_basis_checksum": prepared["rolls"].get(roll_no),
                        "current_basis_checksum": evaluation["basis_checksum"],
                        "current_rule_id": evaluation["rule_id"],
                    }
                )
        return current, not changed, changed

    def publish_batch(
        self,
        *,
        publication_no: str,
        rolls: Iterable[str] | None = None,
        batch_id: str | None = None,
        require_stable: bool = True,
    ) -> dict[str, Any]:
        """Publish one batch as an immutable, fully itemised result snapshot.

        If ``rolls`` is given without a batch, that batch is implicitly created
        and published in the same transaction.  A successfully published
        publication number is immutable (``DuplicatePublication``).

        ``require_stable=True`` (the default) re-derives every roll from the
        current basis under this lock and refuses if it differs from the
        prepared basis.  ``require_stable=False`` explicitly accepts the
        current basis; that basis is used consistently for all rolls in this
        batch, so a batch can never mix bases captured at different moments.
        """
        with self._lock, self._tx() as conn:
            if conn.execute(
                "SELECT 1 FROM publications WHERE publication_no=?", (publication_no,)
            ).fetchone() is not None:
                raise DuplicatePublication(
                    f"publication number {publication_no!r} already exists"
                )
            existing = conn.execute(
                "SELECT * FROM batches WHERE publication_no=?", (publication_no,)
            ).fetchone()
            if existing is not None and existing["status"] == BATCH_PUBLISHED:
                raise DuplicatePublication(
                    f"publication number {publication_no!r} already exists"
                )
            if existing is not None:
                if batch_id is not None and existing["batch_id"] != batch_id:
                    raise DuplicatePublication(
                        f"publication number {publication_no!r} belongs to another batch"
                    )
                batch_id = existing["batch_id"]
                prepared_rolls = list(json.loads(existing["rolls_json"]))
                if rolls is not None:
                    extra = [r for r in self._normalise_rolls(rolls) if r not in prepared_rolls]
                    if extra:
                        raise PublicationNotReady(
                            f"rolls {extra} were not prepared in batch {batch_id}; "
                            "extend the batch preparation first"
                        )
                batch_row = existing
            else:
                if rolls is None:
                    raise GradingValidationError(
                        "publishing a new batch requires its roll numbers"
                    )
                merged = self._normalise_rolls(rolls)
                # Implicit one-shot batch: preparation and publishing happen in
                # the same transaction, so this prepared basis IS the basis at
                # publish time (it never mixes moments).
                evaluations = {
                    roll_no: self._evaluate_sheet(conn, roll_no, require_formal=True)
                    for roll_no in merged
                }
                prepared_basis = {
                    "exam_id": self.exam_id,
                    "rolls": {
                        roll_no: evaluation["basis_checksum"]
                        for roll_no, evaluation in evaluations.items()
                    },
                    "captured_at": now_iso(),
                }
                now = now_iso()
                batch_id = batch_id or f"BATCH-{self.exam_id}-{_checksum(publication_no)[:8]}"
                conn.execute(
                    "INSERT INTO batches(batch_id, exam_id, publication_no, status, "
                    "prepared_basis_json, rolls_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        batch_id, self.exam_id, publication_no, BATCH_PREPARING,
                        canonical_json(prepared_basis), canonical_json(merged), now, now,
                    ),
                )
                batch_row = conn.execute(
                    "SELECT * FROM batches WHERE batch_id=?", (batch_id,)
                ).fetchone()

            evaluations, stable, changed = self._recheck_batch(conn, batch_row)
            if require_stable and not stable:
                raise PublicationBasisChanged(
                    "publication refused: the basis of "
                    f"{[item['roll_no'] for item in changed]} changed after preparation "
                    "(erratum or review decision); re-prepare the batch or publish with "
                    "the current basis explicitly"
                )

            now = now_iso()
            snapshot_rolls = {roll: evaluations[roll] for roll in evaluations}
            students = {
                roll: {
                    "student_id": ev["student_id"],
                    "issue_no": ev["issue_no"],
                    "map_edition_id": ev["map_edition_id"],
                }
                for roll, ev in snapshot_rolls.items()
            }
            detail = {
                roll: {
                    "student_id": ev["student_id"],
                    "issue_no": ev["issue_no"],
                    "map_edition_id": ev["map_edition_id"],
                    "rule_id": ev["rule_id"],
                    "rule_version": ev["rule_version"],
                    "answer_checksum": ev["answer_checksum"],
                    "items": ev["items"],
                    "subtotal": ev["subtotal"],
                    "total_score": ev["total_score"],
                    "item_max_total": ev["item_max_total"],
                    "basis_checksum": ev["basis_checksum"],
                }
                for roll, ev in snapshot_rolls.items()
            }
            totals = {
                "roll_count": len(snapshot_rolls),
                "total_score": sum(ev["total_score"] for ev in snapshot_rolls.values()),
                "maximum_total": sum(ev["item_max_total"] for ev in snapshot_rolls.values()),
            }
            snapshot = {
                "kind": "carto-result-publication/v1",
                "exam_id": self.exam_id,
                "publication_no": publication_no,
                "batch_id": batch_id,
                "published_at": now,
                "strict_basis": bool(require_stable),
                # Deep-copied evaluation fields only: never the mutable
                # ``pending_review_questions`` preview list, so the snapshot is
                # a pure basis-of-record even while previews stay visible.
                "rolls": {
                    roll: {
                        "student_id": ev["student_id"],
                        "issue_no": ev["issue_no"],
                        "map_edition_id": ev["map_edition_id"],
                        "rule_id": ev["rule_id"],
                        "rule_version": ev["rule_version"],
                        "total_score": ev["total_score"],
                        "item_max_total": ev["item_max_total"],
                        "items": ev["items"],
                        "basis_checksum": ev["basis_checksum"],
                    }
                    for roll, ev in snapshot_rolls.items()
                },
                "students": students,
                "details": detail,
                "totals": totals,
            }
            # The strict flag is part of the frozen snapshot; record it on the
            # batch *before* computing the snapshot checksum.  ``snapshot``
            # contains a deep copy of every per-roll evaluation (itemised scores,
            # rule id/version, review round ids) taken under this lock, so it
            # stays frozen even after later rule/review changes.
            conn.execute(
                "UPDATE batches SET strict_published=?, updated_at=? WHERE batch_id=?",
                (1 if require_stable else 0, now, batch_id),
            )
            checksum = _checksum(snapshot)
            conn.execute(
                "INSERT INTO publications(publication_no, exam_id, batch_id, created_at, "
                "rolls_json, students_json, detail_json, totals_json, checksum) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    publication_no, self.exam_id, batch_id, now,
                    canonical_json(snapshot["rolls"]), canonical_json(students),
                    canonical_json(detail), canonical_json(totals), checksum,
                ),
            )
            conn.execute(
                "UPDATE batches SET status=?, updated_at=? WHERE batch_id=?",
                (BATCH_PUBLISHED, now, batch_id),
            )
            return self.publication_view(publication_no)

    def publication_view(self, publication_no: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM publications WHERE publication_no=?", (publication_no,)
            ).fetchone()
        if row is None:
            raise PublicationNotFound(f"no published result {publication_no!r}")
        result = {
            "publication_no": row["publication_no"],
            "exam_id": row["exam_id"],
            "batch_id": row["batch_id"],
            "published_at": row["created_at"],
            "strict_basis": bool(self._strict_flag(row["batch_id"])),
            "rolls": json.loads(row["rolls_json"]),
            "students": json.loads(row["students_json"]),
            "details": json.loads(row["detail_json"]),
            "totals": json.loads(row["totals_json"]),
            "checksum": row["checksum"],
        }
        if not self._publication_checksum_ok(row):
            raise PublicationCorrupt(
                f"publication {publication_no!r} failed its checksum"
            )
        return result

    def _strict_flag(self, batch_id: str) -> int:
        row = self._conn.execute(
            "SELECT strict_published FROM batches WHERE batch_id=?", (batch_id,)
        ).fetchone()
        return int(row["strict_published"] or 0) if row is not None else 0

    def _publication_checksum_ok(self, row: sqlite3.Row) -> bool:
        strict = bool(self._strict_flag(row["batch_id"]))
        snap = {
            "kind": "carto-result-publication/v1",
            "exam_id": row["exam_id"],
            "publication_no": row["publication_no"],
            "batch_id": row["batch_id"],
            "published_at": row["created_at"],
            "strict_basis": strict,
            "rolls": json.loads(row["rolls_json"]),
            "students": json.loads(row["students_json"]),
            "details": json.loads(row["detail_json"]),
            "totals": json.loads(row["totals_json"]),
        }
        return _checksum(snap) == row["checksum"]
