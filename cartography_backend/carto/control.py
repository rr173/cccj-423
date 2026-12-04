"""Control plane: durable correction saga, edition pointers, and recovery.

There is no cross-disk transaction.  The control journal records each rerun
checkpoint; pager operations are idempotent by deterministic op ids.  Readers
only ever use published editions and route each cell to one pager.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Callable

from .bootstrap import SeedRecord, default_seed, default_topology
from .concurrency import KeyedLocks
from .durable import atomic_write_json
from .errors import ConflictError, NotFoundError, PagerCrash, ValidationError
from .exam import ExamBuilder, ExamRequest
from .journal import ControlJournal
from .model import (
    CORRECTION_APPLYING,
    CORRECTION_COMMITTED,
    CORRECTION_FAILED,
    CORRECTION_PENDING,
    CORRECTION_RECOVERING,
    DELETE,
    MOVE,
    OP_TOMBSTONE,
    OP_UPSERT,
    PHASE_AWAITING_COMMIT,
    PHASE_COMMITTED,
    PHASE_FAILED,
    PHASE_NEW_DURABLE,
    PHASE_NOT_EFFECTIVE,
    PHASE_OLD_STILL_PRESENT,
    PHASE_RECOVERING,
    CorrectionRecord,
    CorrectionRequest,
    CornerEvent,
    Edition,
    Topology,
    new_id,
    now_iso,
)
from .pagers import CrashPlan, Pager

PHASE_LABELS = {
    PHASE_NOT_EFFECTIVE: "补正未生效：没有已提交的转籍/删除，当前版保持原格",
    PHASE_OLD_STILL_PRESENT: "中间格：旧街口仍在已发布旧格中，跨片更正尚未完成",
    PHASE_NEW_DURABLE: "中间格：新格条目已在新版分页器日志落盘，控制端尚未发布提交",
    PHASE_AWAITING_COMMIT: "中间格：旧格墓碑与新格写入均已落盘，等待控制端提交版号",
    PHASE_COMMITTED: "已生效：新试卷使用新版；旧印发号仍钉住旧版原格图",
    PHASE_FAILED: "补正失败且未生效，可修正请求后重新提交",
    PHASE_RECOVERING: "恢复中：从复跑断点继续，等待期间不拼接部分补正",
}

Hook = Callable[..., None]


class ControlPlane:
    def __init__(
        self,
        root: Path | str,
        topology: Topology,
        journal: ControlJournal,
        pagers: dict[str, Pager],
        crash_plan: CrashPlan | None = None,
        hooks: dict[str, Hook] | None = None,
    ):
        self.root = Path(root)
        self.control_dir = self.root / "control"
        self.topology = topology
        self.journal = journal
        self.pagers = pagers
        self.crash_plan = crash_plan or CrashPlan()
        self.hooks: dict[str, Hook] = hooks or {}
        self.key_locks = KeyedLocks()
        self._state_lock = threading.RLock()

        self.editions: dict[str, Edition] = {}
        self.published_order: list[str] = []
        self.unit_editions: dict[str, str] = {}
        self.issues: dict[str, str] = {}
        self.corrections: dict[str, CorrectionRecord] = {}
        self.idempotency_keys: dict[str, str] = {}
        # Latest committed logical location.  Historical editions remain in
        # pager event logs and are used by pinned old print issues.
        self.corner_index: dict[str, dict[str, Any]] = {}

        for event in self.journal.read_events():
            self._apply_event(event)

    # ------------------------------------------------------------------ open

    @classmethod
    def open(cls, root: Path | str, hooks: dict[str, Hook] | None = None) -> "ControlPlane":
        root = Path(root)
        topology_path = root / "control" / "topology.json"
        with topology_path.open("r", encoding="utf-8") as handle:
            topology = Topology.from_dict(json.load(handle))
        journal = ControlJournal(root / "control")
        crash_plan = CrashPlan()
        pagers = {
            pager_id: Pager.open(
                pager_id=pager_id,
                format_name=config.format,
                root=root / "pagers",
                crash_plan=crash_plan,
            )
            for pager_id, config in topology.pagers.items()
        }
        return cls(root, topology, journal, pagers, crash_plan, hooks)

    @classmethod
    def bootstrap(
        cls,
        root: Path | str,
        topology: Topology | None = None,
        seed: list[SeedRecord] | None = None,
        register_demo_issue: bool = True,
        hooks: dict[str, Hook] | None = None,
    ) -> "ControlPlane":
        root = Path(root)
        control_dir = root / "control"
        control_dir.mkdir(parents=True, exist_ok=True)
        journal_path = control_dir / "journal.jsonl"
        if journal_path.exists():
            return cls.open(root, hooks=hooks)

        topology = topology or default_topology()
        atomic_write_json(control_dir / "topology.json", topology.to_dict())
        journal = ControlJournal(control_dir)
        crash_plan = CrashPlan()
        pagers = {
            pager_id: Pager.open(
                pager_id=pager_id,
                format_name=config.format,
                root=root / "pagers",
                crash_plan=crash_plan,
            )
            for pager_id, config in topology.pagers.items()
        }
        control = cls(root, topology, journal, pagers, crash_plan, hooks)
        control._initialize_seed(seed or default_seed(), register_demo_issue)
        return control

    def _initialize_seed(self, seed: list[SeedRecord], register_demo_issue: bool) -> None:
        self._append("BOOTSTRAP", {"topology": self.topology.to_dict(), "seed_count": len(seed)})
        seed_edition = Edition(
            edition_id="v0",
            seq=0,
            kind="seed",
            created_at=now_iso(),
            published=True,
            note="initial school cartography edition",
            visible_edition_ids=("v0",),
            publish_seq=0,
        )
        self._append("EDITION_PUBLISHED", {"edition": seed_edition.to_dict()})

        corner_index: dict[str, dict[str, Any]] = {}
        for seed_record in seed:
            corner = seed_record.corner
            cell_id = seed_record.cell_id
            cell = self.topology.cells[cell_id]
            event = CornerEvent(
                op_id=f"seed:{corner.corner_id}",
                edition_seq=0,
                edition_id="v0",
                cell_id=cell_id,
                corner_id=corner.corner_id,
                op=OP_UPSERT,
                ts=now_iso(),
                label=corner.label,
                x=corner.x,
                y=corner.y,
                marker=corner.marker,
            )
            self.pagers[cell.pager_id].write_event(event)
            corner_index[corner.corner_id] = {
                "corner": corner.to_dict(),
                "cell_id": cell_id,
                "deleted": False,
                "edition_id": "v0",
            }

        self._append("SEED_COMMITTED", {"corner_index": corner_index})
        for unit_id in self.topology.units:
            self._append("UNIT_POINTER", {"unit_id": unit_id, "edition_id": "v0"})
        if register_demo_issue:
            self._append(
                "ISSUE_REGISTERED",
                {
                    "issue_no": "ISSUE-PRINT-001",
                    "edition_id": "v0",
                    "note": "旧印发号，必须永久读 v0 原格图",
                },
            )

    # ------------------------------------------------------------- journaling

    def _remember_edition(self, edition: Edition) -> None:
        self.editions[edition.edition_id] = edition
        if edition.edition_id not in self.published_order:
            self.published_order.append(edition.edition_id)

    def _append(self, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        event = self.journal.append(event_type, payload)
        with self._state_lock:
            self._apply_event(event)
        return event

    def _apply_event(self, event: dict[str, Any]) -> None:
        event_type = event["type"]
        payload = event.get("payload", {})

        if event_type == "EDITION_PUBLISHED":
            edition = Edition.from_dict(payload["edition"])
            self._remember_edition(edition)
            return

        if event_type == "SEED_COMMITTED":
            self.corner_index.update(payload["corner_index"])
            return

        if event_type == "UNIT_POINTER":
            self.unit_editions[payload["unit_id"]] = payload["edition_id"]
            return

        if event_type == "ISSUE_REGISTERED":
            self.issues[payload["issue_no"]] = payload["edition_id"]
            return

        if event_type in {
            "CORRECTION_SUBMITTED",
            "CHECKPOINT",
            "CORRECTION_INTERRUPTED",
            "CORRECTION_FAILED",
            "COMMIT_CORRECTION",
        }:
            correction_data = payload.get("correction")
            if correction_data:
                record = CorrectionRecord.from_dict(correction_data)
                self.corrections[record.corr_id] = record
                if record.request.idempotency_key:
                    self.idempotency_keys[record.request.idempotency_key] = record.corr_id

        if event_type == "COMMIT_CORRECTION":
            edition = Edition.from_dict(payload["edition"])
            self._remember_edition(edition)
            location = payload["corner_index"]
            self.corner_index[location["corner"]["corner_id"]] = location
            for unit_id, edition_id in payload.get("unit_editions", {}).items():
                self.unit_editions[unit_id] = edition_id

    def _call_hook(self, name: str, **payload: Any) -> None:
        hook = self.hooks.get(name)
        if hook is not None:
            hook(self, payload)

    def _checkpoint(self, corr_id: str, step: str, **payload: Any) -> dict[str, Any]:
        with self._state_lock:
            record = self.corrections[corr_id]
            checkpoint = {"ts": now_iso(), **payload}
            record.checkpoints[step] = checkpoint
            if record.status == CORRECTION_PENDING:
                record.status = CORRECTION_APPLYING
            record.updated_at = now_iso()
            snapshot = record.to_dict()

        self._append(
            "CHECKPOINT",
            {
                "corr_id": corr_id,
                "step": step,
                "checkpoint": checkpoint,
                "correction": snapshot,
            },
        )
        self._call_hook("checkpoint", corr_id=corr_id, step=step, checkpoint=checkpoint)
        return checkpoint

    # ---------------------------------------------------------------- queries

    def require_correction(self, corr_id: str) -> CorrectionRecord:
        try:
            return self.corrections[corr_id]
        except KeyError as exc:
            raise NotFoundError(f"correction {corr_id!r} does not exist") from exc

    def register_issue(self, issue_no: str, edition_id: str) -> dict[str, Any]:
        if edition_id not in self.editions or not self.editions[edition_id].published:
            raise NotFoundError(f"published edition {edition_id!r} does not exist")
        self._append("ISSUE_REGISTERED", {"issue_no": issue_no, "edition_id": edition_id})
        return {"issue_no": issue_no, "edition_id": edition_id}

    def freeze_exam(self, request: ExamRequest) -> Any:
        """Resolve and freeze the edition at the very start of a read request."""
        self.topology.validate_cells(request.cells)
        with self._state_lock:
            if request.issue_no:
                edition_id = self.issues.get(request.issue_no)
                source = "pinned_print_issue"
                subject = request.issue_no
                if edition_id is None:
                    raise NotFoundError(f"print issue {request.issue_no!r} is not registered")
            elif request.edition_id:
                edition_id = request.edition_id
                source = "explicit_edition"
                subject = request.edition_id
            elif request.unit_id:
                edition_id = self.unit_editions.get(request.unit_id)
                source = "unit_current_edition"
                subject = request.unit_id
                if edition_id is None:
                    raise NotFoundError(f"learning unit {request.unit_id!r} has no edition")
            else:
                raise ValidationError(
                    "exam request requires unit_id, issue_no, or edition_id"
                )

            edition = self.editions.get(edition_id)
            if edition is None or not edition.published:
                raise EditionNotPublished(
                    f"edition {edition_id!r} is unknown or not published; partial "
                    "corrections are never assembled"
                )
            return FrozenEditionLike(edition=edition, source=source, subject_id=subject)

    def build_exam(self, request: ExamRequest) -> Any:
        return ExamBuilder(self).build(request)

    def query_cell(
        self,
        cell_id: str,
        edition_id: str | None = None,
        issue_no: str | None = None,
        slow_seconds: float = 0.0,
    ) -> dict[str, Any]:
        request = ExamRequest(
            cells=[cell_id],
            edition_id=edition_id,
            issue_no=issue_no,
            slow_read_seconds=slow_seconds,
            parallel=False,
        )
        paper = self.build_exam(request)
        return paper.to_dict()

    # ------------------------------------------------------------- corrections

    def submit_correction(
        self,
        request: CorrectionRequest,
        auto_apply: bool = True,
    ) -> CorrectionRecord:
        request.validate()
        self.topology.validate_cells([request.expected_cell_id])
        if request.target_cell_id:
            self.topology.validate_cells([request.target_cell_id])

        if request.idempotency_key:
            existing_id = self.idempotency_keys.get(request.idempotency_key)
            if existing_id is not None:
                return self.require_correction(existing_id)

        with self._state_lock:
            if request.idempotency_key and request.idempotency_key in self.idempotency_keys:
                return self.require_correction(self.idempotency_keys[request.idempotency_key])

            edition_seq = max(
                [edition.seq for edition in self.editions.values()]
                + [record.edition_seq for record in self.corrections.values()]
                + [-1]
            ) + 1
            corr_id = new_id("CORR")
            edition_id = f"v{edition_seq}"
            record = CorrectionRecord(
                corr_id=corr_id,
                request=request,
                created_at=now_iso(),
                edition_id=edition_id,
                edition_seq=edition_seq,
                status=CORRECTION_PENDING,
            )
            self.corrections[corr_id] = record
            if request.idempotency_key:
                self.idempotency_keys[request.idempotency_key] = corr_id
            self._append("CORRECTION_SUBMITTED", {"correction": record.to_dict()})

        if auto_apply:
            self.apply_correction(corr_id)
        return self.require_correction(corr_id)

    def apply_correction(self, corr_id: str) -> CorrectionRecord:
        record = self.require_correction(corr_id)
        if record.status == CORRECTION_COMMITTED:
            return record

        corner_id = record.request.corner_id
        # Per-corner serialization: different corners use different locks.
        with self.key_locks.acquire(f"corner:{corner_id}"):
            record = self.require_correction(corr_id)
            if record.status == CORRECTION_COMMITTED:
                return record

            try:
                location = self.corner_index.get(corner_id)
                if location is None:
                    raise NotFoundError(f"corner {corner_id!r} is not in committed index")
                expected_cell = record.request.expected_cell_id
                if location.get("deleted") or location.get("cell_id") != expected_cell:
                    raise ConflictError(
                        f"correction expects {corner_id} in {expected_cell}, but committed "
                        f"location is {location.get('cell_id')} "
                        f"(deleted={location.get('deleted')})"
                    )

                request = record.request
                old_cell = request.expected_cell_id
                old_pager_id = self.topology.cells[old_cell].pager_id
                affected_units = self.topology.affected_units(old_cell, request.target_cell_id)

                with self._state_lock:
                    record.affected_units = affected_units
                    record.status = CORRECTION_APPLYING
                    record.error = None
                self._checkpoint(
                    corr_id,
                    "PLAN",
                    operation=request.operation,
                    old_cell=old_cell,
                    old_pager_id=old_pager_id,
                    target_cell=request.target_cell_id,
                    affected_units=affected_units,
                )

                corner_data = location["corner"]

                # Step 1: durable new location (move only).  The event is tagged
                # with the unpublished correction edition; exam reads filter by
                # the frozen edition's published visible-id history and cannot
                # see it until the control commit below.
                if request.operation == MOVE:
                    target_cell = request.target_cell_id  # type: ignore[assignment]
                    target_pager_id = self.topology.cells[target_cell].pager_id
                    target_op_id = f"{corr_id}:target"
                    target_event = CornerEvent(
                        op_id=target_op_id,
                        edition_seq=record.edition_seq,
                        edition_id=record.edition_id,
                        cell_id=target_cell,
                        corner_id=corner_id,
                        op=OP_UPSERT,
                        ts=now_iso(),
                        corr_id=corr_id,
                        label=corner_data.get("label", corner_id),
                        x=corner_data.get("x"),
                        y=corner_data.get("y"),
                        marker=corner_data.get("marker", "street_intersection"),
                    )
                    target_result = self.pagers[target_pager_id].write_event(target_event)
                    self._checkpoint(
                        corr_id,
                        "TARGET_WRITTEN",
                        op_id=target_op_id,
                        pager_id=target_pager_id,
                        cell_id=target_cell,
                        already_present=target_result.already_present,
                    )

                # Step 2: tombstone at the old cell in the new edition.  The old
                # v0/v-previous event remains immutable for pinned print issues.
                source_op_id = f"{corr_id}:source-remove"
                source_event = CornerEvent(
                    op_id=source_op_id,
                    edition_seq=record.edition_seq,
                    edition_id=record.edition_id,
                    cell_id=old_cell,
                    corner_id=corner_id,
                    op=OP_TOMBSTONE,
                    ts=now_iso(),
                    corr_id=corr_id,
                    label="",
                    x=None,
                    y=None,
                    marker="",
                )
                source_result = self.pagers[old_pager_id].write_event(source_event)
                self._checkpoint(
                    corr_id,
                    "SOURCE_REMOVED",
                    op_id=source_op_id,
                    pager_id=old_pager_id,
                    cell_id=old_cell,
                    already_present=source_result.already_present,
                )

                # Step 3: single control-plane commit.  This is the visibility
                # point for the new edition and unit current pointers.  The
                # visible history is publication order, not draft allocation
                # order, so an interrupted earlier correction cannot leak into
                # a later-committed unrelated edition.
                committed_at = now_iso()
                with self._state_lock:
                    # Hold the state lock across visible-history selection and
                    # the durable commit append so concurrent commits get a
                    # linear publication order matching their visible history.
                    visible_edition_ids = tuple(self.published_order) + (record.edition_id,)
                    publish_seq = len(self.published_order)
                    edition = Edition(
                        edition_id=record.edition_id,
                        seq=record.edition_seq,
                        kind="correction",
                        created_at=committed_at,
                        corr_id=corr_id,
                        published=True,
                        note=request.reason,
                        visible_edition_ids=visible_edition_ids,
                        publish_seq=publish_seq,
                    )
                    if request.operation == DELETE:
                        new_location: dict[str, Any] = {
                            "corner": corner_data,
                            "cell_id": None,
                            "deleted": True,
                            "old_cell_id": old_cell,
                            "edition_id": record.edition_id,
                        }
                    else:
                        new_location = {
                            "corner": corner_data,
                            "cell_id": request.target_cell_id,
                            "deleted": False,
                            "old_cell_id": old_cell,
                            "edition_id": record.edition_id,
                        }
                    unit_editions = {unit_id: record.edition_id for unit_id in affected_units}

                    record.status = CORRECTION_COMMITTED
                    record.error = None
                    record.updated_at = committed_at
                    final_snapshot = record.to_dict()

                    self._append(
                        "COMMIT_CORRECTION",
                        {
                            "edition": edition.to_dict(),
                            "correction": final_snapshot,
                            "corner_index": new_location,
                            "unit_editions": unit_editions,
                        },
                    )
                self._call_hook(
                    "committed",
                    corr_id=corr_id,
                    edition_id=record.edition_id,
                    affected_units=affected_units,
                )
                return self.require_correction(corr_id)

            except PagerCrash as exc:
                self._mark_interrupted(corr_id, exc)
                raise
            except Exception as exc:  # noqa: BLE001 - persist terminal failure for API/tests
                self._mark_failed(corr_id, exc)
                raise

    def _mark_interrupted(self, corr_id: str, exc: BaseException) -> None:
        with self._state_lock:
            record = self.corrections[corr_id]
            record.status = CORRECTION_RECOVERING
            record.error = f"{type(exc).__name__}: {exc}"
            record.updated_at = now_iso()
            snapshot = record.to_dict()
        try:
            self._append(
                "CORRECTION_INTERRUPTED",
                {
                    "correction": snapshot,
                    "error": record.error,
                    "crash_point": getattr(exc, "point", None),
                    "pager_id": getattr(exc, "pager_id", None),
                    "op_id": getattr(exc, "op_id", None),
                },
            )
        except Exception:
            # The checkpoint before the failing pager call is sufficient for
            # recovery; do not mask the original crash.
            pass

    def _mark_failed(self, corr_id: str, exc: BaseException) -> None:
        with self._state_lock:
            record = self.corrections[corr_id]
            record.status = CORRECTION_FAILED
            record.error = f"{type(exc).__name__}: {exc}"
            record.updated_at = now_iso()
            snapshot = record.to_dict()
        try:
            self._append("CORRECTION_FAILED", {"correction": snapshot, "error": record.error})
        except Exception:
            pass

    # --------------------------------------------------------------- recovery

    def restart_pager(self, pager_id: str) -> dict[str, Any]:
        if pager_id not in self.topology.pagers:
            raise NotFoundError(f"unknown pager {pager_id!r}")
        old = self.pagers.pop(pager_id, None)
        if old is not None:
            old.close()
        config = self.topology.pagers[pager_id]
        new_pager = Pager.open(
            pager_id=pager_id,
            format_name=config.format,
            root=self.root / "pagers",
            crash_plan=self.crash_plan,
        )
        self.pagers[pager_id] = new_pager
        status = new_pager.status()
        self._append("PAGER_RESTARTED", {"pager_id": pager_id, "status": status})
        return status

    def recover_pending(self, corr_id: str | None = None) -> list[dict[str, Any]]:
        if corr_id is not None:
            candidate_ids = [corr_id]
        else:
            candidate_ids = [
                cid
                for cid, record in self.corrections.items()
                if record.status in {CORRECTION_PENDING, CORRECTION_APPLYING, CORRECTION_RECOVERING}
            ]
        results: list[dict[str, Any]] = []
        for cid in candidate_ids:
            record = self.corrections.get(cid)
            if record is None or record.status == CORRECTION_COMMITTED:
                continue
            self.apply_correction(cid)
            results.append(self.require_correction(cid).to_dict())
        return results

    # ------------------------------------------------------------- observability

    def derive_phase(self, record: CorrectionRecord) -> str:
        if record.status == CORRECTION_COMMITTED:
            return PHASE_COMMITTED
        if record.status == CORRECTION_FAILED:
            return PHASE_FAILED
        if record.status == CORRECTION_PENDING and not record.checkpoints:
            return PHASE_NOT_EFFECTIVE

        request = record.request
        target_op_id = f"{record.corr_id}:target"
        source_op_id = f"{record.corr_id}:source-remove"

        def op_durable(op_id: str) -> bool:
            return any(pager.has_op(op_id) for pager in self.pagers.values())

        target_durable = (
            "TARGET_WRITTEN" in record.checkpoints or op_durable(target_op_id)
        )
        source_durable = (
            "SOURCE_REMOVED" in record.checkpoints or op_durable(source_op_id)
        )

        if request.operation == DELETE:
            return PHASE_AWAITING_COMMIT if source_durable else PHASE_OLD_STILL_PRESENT
        if source_durable and target_durable:
            return PHASE_AWAITING_COMMIT
        if target_durable:
            return PHASE_NEW_DURABLE
        return PHASE_OLD_STILL_PRESENT

    def correction_view(self, corr_id: str) -> dict[str, Any]:
        record = self.require_correction(corr_id)
        phase = self.derive_phase(record)
        return {
            "correction": record.to_dict(),
            "phase": phase,
            "phase_label": PHASE_LABELS[phase],
            "effective": record.status == CORRECTION_COMMITTED,
            "committed_location": self.corner_index.get(record.request.corner_id),
            "corner_pager_events": self.corner_presence(record.request.corner_id),
            "recovery_required": record.status
            in {CORRECTION_PENDING, CORRECTION_APPLYING, CORRECTION_RECOVERING},
        }

    def corner_presence(self, corner_id: str) -> dict[str, list[dict[str, Any]]]:
        return {
            pager_id: [event.to_dict() for event in pager.find_corner(corner_id)]
            for pager_id, pager in self.pagers.items()
        }

    def inspect_corner(self, corner_id: str) -> dict[str, Any]:
        corrections = [
            record
            for record in self.corrections.values()
            if record.request.corner_id == corner_id
        ]
        corrections.sort(key=lambda item: item.created_at)
        latest_view = self.correction_view(corrections[-1].corr_id) if corrections else None
        return {
            "corner_id": corner_id,
            "committed_location": self.corner_index.get(corner_id),
            "pager_presence": self.corner_presence(corner_id),
            "correction_count": len(corrections),
            "latest_correction": latest_view,
            "distinguishable_states": {
                "not_effective": PHASE_NOT_EFFECTIVE,
                "old_not_removed": PHASE_OLD_STILL_PRESENT,
                "new_transferred": PHASE_NEW_DURABLE,
                "committed": PHASE_COMMITTED,
            },
        }

    def snapshot_status(self) -> dict[str, Any]:
        return {
            "root": str(self.root),
            "topology": self.topology.to_dict(),
            "editions": [edition.to_dict() for edition in sorted(self.editions.values(), key=lambda e: e.seq)],
            "unit_editions": dict(self.unit_editions),
            "issues": dict(self.issues),
            "corrections": {cid: record.to_dict() for cid, record in self.corrections.items()},
            "pagers": {pid: pager.status() for pid, pager in self.pagers.items()},
        }

    def close(self) -> None:
        with self._state_lock:
            if getattr(self, "_closed", False):
                return
            self._closed = True
            for pager in self.pagers.values():
                pager.close()


class FrozenEditionLike:
    """Small adapter satisfying ExamBuilder's FrozenEdition shape."""

    def __init__(self, edition: Edition, source: str, subject_id: str | None):
        self.edition = edition
        self.source = source
        self.subject_id = subject_id

    @property
    def edition_id(self) -> str:
        return self.edition.edition_id

    @property
    def edition_seq(self) -> int:
        return self.edition.seq
