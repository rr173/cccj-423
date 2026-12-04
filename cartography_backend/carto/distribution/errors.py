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
