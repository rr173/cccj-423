"""Signed handoff envelope files exchanged between rooms via physical media.

A handoff file is self describing and authenticated:

* ``checksum`` is a sha256 over the canonical JSON of the envelope payload and
  detects accidental corruption / tampering of the file itself;
* ``hmac`` is a keyed sha256 over the same canonical payload using the shared
  exam secret, so a room only accepts handoffs minted by the provisioned exam.

Room nodes never contact the academic-affairs node while an exam is running.
Re-delivery of an already applied envelope is idempotent; a stale envelope from
a room that has since lost custody (a longer chain exists) is rejected and can
never resurrect issuance eligibility.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..durable import atomic_write_json
from ..model import canonical_json, now_iso
from .errors import HandoffRejected

ENVELOPE_KIND = "carto-room-handoff/v1"
EVENT_TRANSFERRED = "TRANSFERRED"
EVENT_RECEIVED = "RECEIVED"
EVENT_ISSUED = "ISSUED"


def new_secret() -> str:
    """Generate a random shared exam secret (hex)."""
    return secrets.token_hex(32)


def payload_checksum(payload: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def payload_hmac(payload: dict[str, Any], secret: str) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        canonical_json(payload).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


@dataclass(frozen=True)
class HandoffEnvelope:
    kind: str
    handoff_id: str
    exam_id: str
    seq: int
    student_id: str
    issue_no: str
    from_room: str
    to_room: str
    previous_handoff_id: str | None
    created_at: str
    checksum: str
    hmac: str

    def payload(self) -> dict[str, Any]:
        """Authenticated payload (everything except the two signatures)."""
        return {
            "kind": self.kind,
            "handoff_id": self.handoff_id,
            "exam_id": self.exam_id,
            "seq": self.seq,
            "student_id": self.student_id,
            "issue_no": self.issue_no,
            "from_room": self.from_room,
            "to_room": self.to_room,
            "previous_handoff_id": self.previous_handoff_id,
            "created_at": self.created_at,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self.payload(), "checksum": self.checksum, "hmac": self.hmac}

    @classmethod
    def mint(
        cls,
        *,
        handoff_id: str,
        exam_id: str,
        seq: int,
        student_id: str,
        issue_no: str,
        from_room: str,
        to_room: str,
        previous_handoff_id: str | None,
        secret: str,
        created_at: str | None = None,
    ) -> "HandoffEnvelope":
        payload = {
            "kind": ENVELOPE_KIND,
            "handoff_id": handoff_id,
            "exam_id": exam_id,
            "seq": seq,
            "student_id": student_id,
            "issue_no": issue_no,
            "from_room": from_room,
            "to_room": to_room,
            "previous_handoff_id": previous_handoff_id,
            "created_at": created_at or now_iso(),
        }
        return cls(
            kind=payload["kind"],
            handoff_id=payload["handoff_id"],
            exam_id=payload["exam_id"],
            seq=payload["seq"],
            student_id=payload["student_id"],
            issue_no=payload["issue_no"],
            from_room=payload["from_room"],
            to_room=payload["to_room"],
            previous_handoff_id=payload["previous_handoff_id"],
            created_at=payload["created_at"],
            checksum=payload_checksum(payload),
            hmac=payload_hmac(payload, secret),
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "HandoffEnvelope":
        required = {
            "kind",
            "handoff_id",
            "exam_id",
            "seq",
            "student_id",
            "issue_no",
            "from_room",
            "to_room",
            "previous_handoff_id",
            "created_at",
            "checksum",
            "hmac",
        }
        missing = required - set(data)
        if missing:
            raise HandoffRejected(f"handoff envelope missing fields: {sorted(missing)}")
        return cls(**{field: data[field] for field in required})

    def verify(self, *, secret: str, expected_exam_id: str) -> None:
        """Validate envelope kind, checksum, HMAC, and exam binding."""
        if self.kind != ENVELOPE_KIND:
            raise HandoffRejected(f"unknown envelope kind {self.kind!r}")
        if self.exam_id != expected_exam_id:
            raise HandoffRejected(
                f"handoff exam {self.exam_id!r} does not match local exam {expected_exam_id!r}"
            )
        expected_checksum = payload_checksum(self.payload())
        if not hmac.compare_digest(expected_checksum, self.checksum):
            raise HandoffRejected(f"handoff {self.handoff_id!r} checksum mismatch (corrupt file)")
        expected_hmac = payload_hmac(self.payload(), secret)
        if not hmac.compare_digest(expected_hmac, self.hmac):
            raise HandoffRejected(f"handoff {self.handoff_id!r} signature invalid (forged file)")


def write_envelope(path: Path, envelope: HandoffEnvelope) -> None:
    """Durably write an envelope JSON file (temp file + atomic rename + fsync)."""
    atomic_write_json(path, envelope.to_dict())


def read_envelope(path: Path) -> HandoffEnvelope:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError as exc:
        raise HandoffRejected(f"handoff file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise HandoffRejected(f"handoff file {path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise HandoffRejected(f"handoff file {path} must contain a JSON object")
    return HandoffEnvelope.from_dict(data)
