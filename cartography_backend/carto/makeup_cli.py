"""Command line for make-up testing rounds, reservations and group reassignments.

Run ``python -m carto.makeup_cli --help`` for the full command list.  The data
root is shared with the distribution and grading subsystems; opening a round
references an already published official grade publication number in
``grading.db``.  Processing time is a simulated, monotonic integer minute that
every time-sensitive command may advance via ``--minute``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .distribution.errors import DistributionError
from .makeup import MakeupService


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _json_arg(raw: str | None, *, default: Any = None) -> Any:
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"invalid JSON argument: {exc}") from exc


def _open(args: argparse.Namespace) -> MakeupService:
    return MakeupService(Path(args.root) / "academy")


def _minute(args: argparse.Namespace) -> int | None:
    return getattr(args, "minute", None)


# --------------------------------------------------------------- round/clock


def _cmd_clock(args: argparse.Namespace) -> int:
    svc = _open(args)
    try:
        _print_json(svc.advance_clock(args.minute))
        return 0
    finally:
        svc.close()


def _cmd_round_open(args: argparse.Namespace) -> int:
    svc = _open(args)
    try:
        seats = _json_arg(args.seats)
        _print_json(
            svc.open_round(
                publication_no=args.publication_no,
                total_cutoff=args.cutoff,
                seats=seats,
                round_id=args.round_id,
                now=_minute(args),
            )
        )
        return 0
    finally:
        svc.close()


def _cmd_round_show(args: argparse.Namespace) -> int:
    svc = _open(args)
    try:
        _print_json(svc.round_view())
        return 0
    finally:
        svc.close()


def _cmd_eligible(args: argparse.Namespace) -> int:
    svc = _open(args)
    try:
        _print_json(svc.eligible_students())
        return 0
    finally:
        svc.close()


def _cmd_seats(args: argparse.Namespace) -> int:
    svc = _open(args)
    try:
        _print_json(svc.seats())
        return 0
    finally:
        svc.close()


# ------------------------------------------------------------ reservations


def _cmd_book(args: argparse.Namespace) -> int:
    svc = _open(args)
    try:
        _print_json(
            svc.book_seat(
                student_id=args.student_id, seat_no=args.seat_no, now=_minute(args)
            )
        )
        return 0
    finally:
        svc.close()


def _cmd_cancel(args: argparse.Namespace) -> int:
    svc = _open(args)
    try:
        _print_json(
            svc.cancel_reservation(student_id=args.student_id, now=_minute(args))
        )
        return 0
    finally:
        svc.close()


def _cmd_reservations(args: argparse.Namespace) -> int:
    svc = _open(args)
    try:
        _print_json(svc.list_reservations(include_closed=args.all))
        return 0
    finally:
        svc.close()


def _cmd_reservation_student(args: argparse.Namespace) -> int:
    svc = _open(args)
    try:
        _print_json(svc.reservation_for_student(args.student_id))
        return 0
    finally:
        svc.close()


# --------------------------------------------------------------- schemes


def _cmd_scheme_create(args: argparse.Namespace) -> int:
    svc = _open(args)
    try:
        _print_json(
            svc.create_group_reassignment(
                submissions=_json_arg(args.submissions),
                deadline_minute=args.deadline,
                scheme_id=args.scheme_id,
                now=_minute(args),
            )
        )
        return 0
    finally:
        svc.close()


def _cmd_scheme_confirm(args: argparse.Namespace) -> int:
    svc = _open(args)
    try:
        _print_json(
            svc.confirm_scheme(
                scheme_id=args.scheme_id,
                student_id=args.student_id,
                now=_minute(args),
            )
        )
        return 0
    finally:
        svc.close()


def _cmd_scheme_reject(args: argparse.Namespace) -> int:
    svc = _open(args)
    try:
        _print_json(
            svc.reject_scheme(
                scheme_id=args.scheme_id,
                student_id=args.student_id,
                now=_minute(args),
            )
        )
        return 0
    finally:
        svc.close()


def _cmd_scheme_show(args: argparse.Namespace) -> int:
    svc = _open(args)
    try:
        _print_json(svc.get_scheme(args.scheme_id))
        return 0
    finally:
        svc.close()


def _cmd_scheme_list(args: argparse.Namespace) -> int:
    svc = _open(args)
    try:
        _print_json(svc.list_schemes(pending_only=args.pending_only))
        return 0
    finally:
        svc.close()


# --------------------------------------------------------------- check-in


def _cmd_checkin(args: argparse.Namespace) -> int:
    svc = _open(args)
    try:
        _print_json(
            svc.check_in(
                student_id=args.student_id,
                voucher_no=args.voucher_no,
                now=_minute(args),
            )
        )
        return 0
    finally:
        svc.close()


def _cmd_checkins(args: argparse.Namespace) -> int:
    svc = _open(args)
    try:
        _print_json(svc.list_checkins())
        return 0
    finally:
        svc.close()


def _cmd_events(args: argparse.Namespace) -> int:
    svc = _open(args)
    try:
        _print_json(svc.events())
        return 0
    finally:
        svc.close()


# ------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="carto-makeup",
        description="Make-up testing rounds: reservations, group reassignment, check-in",
    )
    parser.add_argument("--root", default="./distdata", help="distribution/grading data root")
    sub = parser.add_subparsers(dest="group", required=True)

    def add_minute(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--minute", type=int, default=None,
            help="advance the monotonic processing minute while handling this call",
        )

    p = sub.add_parser("clock", help="advance/read the simulated processing minute")
    p.add_argument("minute", type=int, help="new minute (must not go backwards)")
    p.set_defaults(func=_cmd_clock)

    p = sub.add_parser("round-open", help="open a make-up round from an official publication")
    p.add_argument("--publication-no", required=True)
    p.add_argument("--cutoff", required=True, type=int, help="total-score cutoff (strict)")
    p.add_argument(
        "--seats", required=True,
        help='JSON list, e.g. [{"seat_no":"SEAT-1","session_label":"A","opens_at":30,"closes_at":60}]',
    )
    p.add_argument("--round-id")
    add_minute(p)
    p.set_defaults(func=_cmd_round_open)

    p = sub.add_parser("round-show", help="show the current round, seats and frozen list")
    p.set_defaults(func=_cmd_round_show)
    p = sub.add_parser("eligible", help="list frozen eligible students")
    p.set_defaults(func=_cmd_eligible)
    p = sub.add_parser("seats", help="list registered seats and windows")
    p.set_defaults(func=_cmd_seats)

    p = sub.add_parser("book", help="book an empty unopened seat")
    p.add_argument("--student-id", required=True)
    p.add_argument("--seat-no", required=True)
    add_minute(p)
    p.set_defaults(func=_cmd_book)

    p = sub.add_parser("cancel", help="cancel the student's current reservation")
    p.add_argument("--student-id", required=True)
    add_minute(p)
    p.set_defaults(func=_cmd_cancel)

    p = sub.add_parser("reservations", help="list reservations (held only unless --all)")
    p.add_argument("--all", action="store_true", help="include cancelled/expired/superseded/checked-in")
    p.set_defaults(func=_cmd_reservations)

    p = sub.add_parser("reservation", help="show one student's current held reservation")
    p.add_argument("--student-id", required=True)
    p.set_defaults(func=_cmd_reservation_student)

    p = sub.add_parser("scheme-create", help="create a group reassignment scheme")
    p.add_argument(
        "--submissions", required=True,
        help='JSON in submission order: [{"student_id":"S1","targets":["SEAT-2","SEAT-3"]}]',
    )
    p.add_argument("--deadline", required=True, type=int, help="administrator deadline minute")
    p.add_argument("--scheme-id")
    add_minute(p)
    p.set_defaults(func=_cmd_scheme_create)

    p = sub.add_parser("scheme-confirm", help="a selected student confirms a scheme")
    p.add_argument("--scheme-id", required=True)
    p.add_argument("--student-id", required=True)
    add_minute(p)
    p.set_defaults(func=_cmd_scheme_confirm)

    p = sub.add_parser("scheme-reject", help="a selected student rejects a scheme")
    p.add_argument("--scheme-id", required=True)
    p.add_argument("--student-id", required=True)
    add_minute(p)
    p.set_defaults(func=_cmd_scheme_reject)

    p = sub.add_parser("scheme-show", help="show a scheme and its confirmation progress")
    p.add_argument("--scheme-id", required=True)
    p.set_defaults(func=_cmd_scheme_show)

    p = sub.add_parser("scheme-list", help="list schemes")
    p.add_argument("--pending-only", action="store_true")
    p.set_defaults(func=_cmd_scheme_list)

    p = sub.add_parser("checkin", help="confirm attendance with the current voucher")
    p.add_argument("--student-id", required=True)
    p.add_argument("--voucher-no", required=True)
    add_minute(p)
    p.set_defaults(func=_cmd_checkin)

    p = sub.add_parser("checkins", help="list attendance records")
    p.set_defaults(func=_cmd_checkins)

    p = sub.add_parser("events", help="list the durable make-up event log")
    p.set_defaults(func=_cmd_events)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (DistributionError, ValueError) as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
