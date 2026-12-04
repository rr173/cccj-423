"""Domain and infrastructure errors for the cartography exercise backend."""

from __future__ import annotations


class CartoError(Exception):
    """Base class for all expected backend errors."""


class ValidationError(CartoError):
    """A request or durable record violates the map domain rules."""


class NotFoundError(CartoError):
    """A requested cell, corner, edition, issue, or correction does not exist."""


class ConflictError(CartoError):
    """A correction conflicts with the currently committed corner location."""


class EditionNotPublished(CartoError):
    """A request tried to read an edition that is not visible to exam readers."""


class ExamConsistencyError(CartoError):
    """The assembled paper would omit or duplicate a corner."""


class PagerError(CartoError):
    """A pager disk/format operation failed."""


class PagerCrash(PagerError):
    """
    Simulated or observed pager kill.

    The exception is raised at a durable crash point.  The data directory is
    left behind so a new Pager instance can replay the append-only log.
    """

    def __init__(self, pager_id: str, point: str, op_id: str | None = None):
        self.pager_id = pager_id
        self.point = point
        self.op_id = op_id
        super().__init__(
            f"pager {pager_id!r} was killed at {point!r}"
            + (f" for op {op_id!r}" if op_id else "")
        )


class PagerUnavailable(PagerError):
    """The pager has not been restarted after an interruption."""


class RecoveryRequired(CartoError):
    """A correction has durable checkpoints but has not reached commit."""
