"""Command-line entry point for initializing, querying, recovering, and serving."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .control import ControlPlane
from .exam import ExamRequest
from .model import CorrectionRequest, MOVE, DELETE
from .server import serve


def _add_root(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", default="./cartodata", help="durable data directory")


def _cmd_init(args: argparse.Namespace) -> int:
    control = ControlPlane.bootstrap(args.root, register_demo_issue=not args.no_issue)
    status = control.snapshot_status()
    print(f"initialized cartography backend at {Path(args.root).resolve()}")
    print("pagers:")
    for pager_id, pager_status in status["pagers"].items():
        print(
            f"  - {pager_id} format={pager_status['format']} "
            f"events={pager_status['event_count']} path={pager_status['data_path']}"
        )
    print(f"edition(s): {', '.join(control.editions)}")
    if not args.no_issue:
        print("demo old print issue: ISSUE-PRINT-001 -> v0")
    control.close()
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    control = ControlPlane.bootstrap(args.root)
    try:
        print(json.dumps(control.snapshot_status(), ensure_ascii=False, indent=2, default=str))
    finally:
        control.close()
    return 0


def _cmd_exam(args: argparse.Namespace) -> int:
    cells = [cell.strip() for cell in args.cells.split(",") if cell.strip()]
    request = ExamRequest(
        cells=cells,
        unit_id=args.unit,
        issue_no=args.issue,
        edition_id=args.edition,
        slow_read_seconds=args.slow,
        parallel=not args.sequential,
    )
    control = ControlPlane.bootstrap(args.root)
    try:
        paper = control.build_exam(request)
        if args.text:
            print(paper.render_text())
        else:
            print(json.dumps(paper.to_dict(), ensure_ascii=False, indent=2))
    finally:
        control.close()
    return 0


def _cmd_correct(args: argparse.Namespace) -> int:
    operation = MOVE if args.operation == "move" else DELETE
    request = CorrectionRequest(
        corner_id=args.corner,
        operation=operation,
        expected_cell_id=args.expected,
        target_cell_id=args.target,
        reason=args.reason or "",
        idempotency_key=args.idempotency_key,
    )
    control = ControlPlane.bootstrap(args.root)
    try:
        record = control.submit_correction(request, auto_apply=not args.dry_run)
        print(json.dumps(control.correction_view(record.corr_id), ensure_ascii=False, indent=2, default=str))
        return 0
    finally:
        control.close()


def _cmd_recover(args: argparse.Namespace) -> int:
    control = ControlPlane.bootstrap(args.root)
    try:
        recovered = control.recover_pending(args.corr_id)
        print(json.dumps({"recovered": recovered}, ensure_ascii=False, indent=2, default=str))
    finally:
        control.close()
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    serve(args.root, host=args.host, port=args.port)
    return 0


def _cmd_demo(args: argparse.Namespace) -> int:
    from .demo import run_demo

    run_demo(keep=args.keep)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="carto", description="School cartography exercise-map backend")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="create durable topology and seed data")
    _add_root(p_init)
    p_init.add_argument("--no-issue", action="store_true", help="do not register demo old print issue")
    p_init.set_defaults(func=_cmd_init)

    p_status = sub.add_parser("status", help="print durable control/pager status as JSON")
    _add_root(p_status)
    p_status.set_defaults(func=_cmd_status)

    p_exam = sub.add_parser("exam", help="assemble a puzzle exam from cells")
    _add_root(p_exam)
    p_exam.add_argument("--cells", required=True, help="comma-separated cell ids, e.g. A1,B1")
    group = p_exam.add_mutually_exclusive_group()
    group.add_argument("--unit", help="learning unit id; uses its current edition")
    group.add_argument("--issue", help="pinned old print issue number")
    group.add_argument("--edition", help="explicit published edition id")
    p_exam.add_argument("--slow", type=float, default=0.0, help="simulate slow read seconds per cell")
    p_exam.add_argument("--sequential", action="store_true", help="disable parallel cell queries")
    p_exam.add_argument("--text", action="store_true", help="render a readable text sheet")
    p_exam.set_defaults(func=_cmd_exam)

    p_correct = sub.add_parser("correct", help="submit and apply a location correction")
    _add_root(p_correct)
    p_correct.add_argument("--corner", required=True)
    p_correct.add_argument("--operation", choices=["move", "delete"], required=True)
    p_correct.add_argument("--expected", required=True, help="currently committed cell id")
    p_correct.add_argument("--target", help="target cell id for move")
    p_correct.add_argument("--reason", default="")
    p_correct.add_argument("--idempotency-key")
    p_correct.add_argument("--dry-run", action="store_true", help="persist but do not apply")
    p_correct.set_defaults(func=_cmd_correct)

    p_recover = sub.add_parser("recover", help="resume interrupted corrections from checkpoints")
    _add_root(p_recover)
    p_recover.add_argument("--corr-id")
    p_recover.set_defaults(func=_cmd_recover)

    p_serve = sub.add_parser("serve", help="start the JSON HTTP backend")
    _add_root(p_serve)
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.set_defaults(func=_cmd_serve)

    p_demo = sub.add_parser("demo", help="run the end-to-end narrative including crash recovery")
    _add_root(p_demo)
    p_demo.add_argument("--keep", action="store_true", help="keep the demo data directory")
    p_demo.set_defaults(func=_cmd_demo)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
