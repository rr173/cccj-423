"""Offline paper distribution and room handoff subsystem.

The invigilator side runs with one durable database per exam room.  Rooms never
share storage and never talk to the academic-affairs node during an exam: the
only integration points are signed handoff envelope files (student moves) and
room ledger bundles (post-hoc upload).  Academic affairs reconciles whatever
arrives, in whatever order, into its own durable database.
"""

from .academy import Academy
from .handoff import HandoffEnvelope
from .room import RoomNode

__all__ = ["Academy", "HandoffEnvelope", "RoomNode"]
