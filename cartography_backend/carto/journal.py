"""Append-only control-plane journal.

The control plane is the only component that may make a cross-pager decision.
Its journal is the rerun checkpoint: every saga step is appended and fsynced
before the next external effect is considered complete.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from .durable import append_fsync
from .model import now_iso


class ControlJournal:
    def __init__(self, root: Path | str):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "journal.jsonl"
        self._write_lock = threading.Lock()
        self._event_seq = 0
        if self.path.exists():
            with self.path.open("r", encoding="utf-8") as handle:
                self._event_seq = sum(1 for _ in handle)

    def append(self, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        event = {
            "event_seq": self._event_seq + 1,
            "ts": now_iso(),
            "type": event_type,
            "payload": payload,
        }
        line = json.dumps(event, ensure_ascii=False, sort_keys=True)
        with self._write_lock:
            append_fsync(self.path, line)
            self._event_seq += 1
            event["event_seq"] = self._event_seq
        return event

    def read_events(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        events: list[dict[str, Any]] = []
        with self.path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    raise RuntimeError(
                        f"corrupt control journal {self.path}:{line_number}: {exc}"
                    ) from exc
        return events
