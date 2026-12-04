"""Errors raised by the distribution/handoff subsystem."""

from __future__ import annotations

from ..errors import CartoError


class DistributionError(CartoError):
    """Base class for paper distribution errors."""


class AlreadyProvisioned(DistributionError):
    """A room/academy database already exists and must not be overwritten."""


class NotProvisioned(DistributionError):
    """The durable node has not been provisioned yet."""


class IdempotencyConflict(DistributionError):
    """The same caller reference was reused with different request content."""


class RuleViolation(DistributionError):
    """An issuance or handoff request violates the exam distribution rules."""


class UnknownStudent(RuleViolation):
    """The student is not (currently) entrusted to this room."""


class UnknownRoll(RuleViolation):
    """The roll number is not held by this room."""


class RollAlreadyIssued(RuleViolation):
    """The roll was already handed out and cannot be issued again."""


class StudentAlreadyIssued(RuleViolation):
    """The student already holds a paper; a student can only receive one."""


class IssueMismatch(RuleViolation):
    """The requested print-issue number does not match the registered one."""


class NotCustodian(RuleViolation):
    """This room is no longer responsible for the student."""


class HandoffRejected(DistributionError):
    """A handoff envelope failed validation or is stale/duplicate."""


class BundleRejected(DistributionError):
    """An uploaded ledger bundle is malformed or not attributable to a room."""


# ---------------------------------------------------------------------------
# Grading / erratum / review / publication errors
# ---------------------------------------------------------------------------


class GradingError(DistributionError):
    """Base class for scoring, review and publication errors."""


class GradingValidationError(GradingError, ValueError):
    """A question, rule, answer, score or request is not in the allowed shape."""


class AnswerSheetConflict(GradingError):
    """The same roll already has a different original answer sheet."""


class UnknownQuestion(GradingError):
    """The question number is not part of this exam's fixed question catalog."""


class RuleNotFound(GradingError):
    """No scoring rule exists for the print issue + pinned map edition."""


class RuleAlreadyExists(GradingError):
    """A first rule set already exists; later changes must be corrections."""


class IssuanceNotConfirmed(GradingError):
    """The roll is not confirmed by academic affairs as issued to a student."""


class IssuanceLinkConflict(GradingError):
    """The roll was already linked to a different confirmed issuance."""


class ReviewAlreadyPending(GradingError):
    """The same roll + question already has one pending review round."""


class ReviewAlreadyDecided(GradingError):
    """A valid review decision already exists for this roll + question."""


class ReviewNotFound(GradingError):
    """No review round exists for this identifier."""


class ReviewNeedsReopen(GradingError):
    """An earlier erratum voided this round; reopen under the current rules."""


class InvalidReviewDecision(GradingError):
    """A review decision must be an integer between 0 and the question full score."""


class QuestionPendingReview(GradingError):
    """A question still awaits adjudication and cannot enter formal results."""


class PublicationNotReady(GradingError):
    """At least one roll in the batch cannot produce a formal score."""


class PublicationNotFound(GradingError):
    """No published result exists for that publication number."""


class BatchAlreadyPublished(GradingError):
    """A preparation batch has already been published and is frozen."""


class DuplicatePublication(GradingError):
    """The requested publication number already exists."""


class PublicationBasisChanged(GradingError):
    """Strict publication refused because a prepared basis changed meanwhile."""


class PublicationCorrupt(GradingError):
    """The durable publication snapshot failed its checksum."""


# ---------------------------------------------------------------------------
# Make-up testing rounds, reservations, group reassignments, check-in
# ---------------------------------------------------------------------------


class MakeupError(DistributionError):
    """Base class for make-up testing round / reservation / scheme errors."""


class MakeupValidationError(MakeupError, ValueError):
    """A make-up request is not in the allowed shape."""


class MakeupRoundAlreadyOpen(MakeupError):
    """A make-up round for this exam is already open; only one round at a time."""


class MakeupRoundNotOpen(MakeupError):
    """The make-up round has not been opened yet."""


class MakeupPublicationNotFound(MakeupError):
    """The referenced official grade publication does not exist."""


class MakeupSeatInvalid(MakeupError):
    """A seat is unknown, duplicated, or has an invalid time window."""


class MakeupSeatLimitExceeded(MakeupError):
    """At most 40 individually bookable seats may be registered per round."""


class StudentNotEligible(MakeupError):
    """The student is not on the round's frozen failing-student list."""


class SeatNotOpen(MakeupError):
    """The seat's opening minute has arrived; booking/change is no longer allowed."""


class SeatOccupied(MakeupError):
    """The seat is already held by a valid reservation."""


class SeatReserved(MakeupError):
    """The empty seat is held for a pending reassignment scheme."""


class NoValidReservation(MakeupError):
    """The student has no current valid reservation to act on."""


class StudentAlreadyCheckedIn(MakeupError):
    """The student has already checked in and cannot book again."""


class SchemeNotPending(MakeupError):
    """The scheme is not in a pending-confirmation state."""


class SchemeExpired(MakeupError):
    """The scheme reached its effective deadline minute and is no longer valid."""


class NotSchemeParticipant(MakeupError):
    """The student is not one of the scheme's selected participants."""


class SchemeAlreadyDecided(MakeupError):
    """A participant already rejected the scheme; further confirmations are moot."""


class CheckInWindowClosed(MakeupError):
    """Check-in is only accepted between the seat opening and closing minute."""


class MakeupClockError(MakeupError):
    """The simulated processing minute cannot move backwards."""
