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
