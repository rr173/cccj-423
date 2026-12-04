"""Command line for the offline paper distribution / room handoff subsystem.

Top-level layout under one data root::

    <root>/academy/academy.db          academic-affairs node
    <root>/rooms/<room_id>/room.db     one autonomous database per exam room
    <root>/rooms/<room_id>/inbox|outbox|bundles

Run ``python -m carto.distribution.cli --help`` for the full command list.
Everything works fully offline and only uses the Python standard library.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .academy import Academy
from .errors import DistributionError
from .handoff import new_secret
from .room import RoomNode


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _load_manifest(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    for field in ("exam_id", "students", "rolls"):
        if field not in manifest:
            raise DistributionError(f"manifest {path} missing field {field!r}")
    return manifest


def _rooms_root(root: Path) -> Path:
    return root / "rooms"


def _academy_dir(root: Path) -> Path:
    return root / "academy"


# --------------------------------------------------------------------- academy


def _cmd_academy_provision(args: argparse.Namespace) -> int:
    root = Path(args.root)
    manifest = _load_manifest(Path(args.manifest))
    secret = args.secret or new_secret()
    academy = Academy.provision(
        root,
        exam_id=manifest["exam_id"],
        secret=secret,
        students=manifest["students"],
        rolls=manifest["rolls"],
        map_issues=manifest.get("map_issues"),
    )
    try:
        roster_by_room: dict[str, list[dict[str, str]]] = {}
        for student in manifest["students"]:
            roster_by_room.setdefault(student["initial_room"], []).append(student)
        rolls_by_room: dict[str, list[dict[str, str]]] = {}
        for roll in manifest["rolls"]:
            rolls_by_room.setdefault(roll["room_id"], []).append(roll)
        provisioned_rooms = []
        for room_id in sorted(set(roster_by_room) | set(rolls_by_room)):
            RoomNode.provision(
                _rooms_root(root),
                room_id=room_id,
                exam_id=manifest["exam_id"],
                secret=secret,
                roster=roster_by_room.get(room_id, []),
                rolls=rolls_by_room.get(room_id, []),
            )
            provisioned_rooms.append(room_id)
        _print_json(
            {
                "provisioned": True,
                "exam_id": manifest["exam_id"],
                "academy_dir": str(_academy_dir(root)),
                "rooms": provisioned_rooms,
                "secret": secret,
            }
        )
        return 0
    finally:
        academy.close()


def _open_academy(args: argparse.Namespace) -> Academy:
    return Academy.open(_academy_dir(Path(args.root)))


def _cmd_academy_ingest(args: argparse.Namespace) -> int:
    academy = _open_academy(args)
    try:
        _print_json(academy.ingest_bundle_file(args.bundle))
        return 0
    finally:
        academy.close()


def _cmd_academy_student(args: argparse.Namespace) -> int:
    academy = _open_academy(args)
    try:
        _print_json(academy.student_record(args.student_id))
        return 0
    finally:
        academy.close()


def _cmd_academy_roll(args: argparse.Namespace) -> int:
    academy = _open_academy(args)
    try:
        _print_json(academy.roll_record(args.roll_no))
        return 0
    finally:
        academy.close()


def _cmd_academy_list(args: argparse.Namespace) -> int:
    academy = _open_academy(args)
    try:
        _print_json(academy.list_students())
        return 0
    finally:
        academy.close()


def _cmd_academy_anomalies(args: argparse.Namespace) -> int:
    academy = _open_academy(args)
    try:
        _print_json(academy.list_anomalies())
        return 0
    finally:
        academy.close()


def _cmd_academy_handoffs(args: argparse.Namespace) -> int:
    academy = _open_academy(args)
    try:
        _print_json(academy.list_handoffs(args.student_id))
        return 0
    finally:
        academy.close()


def _cmd_academy_summary(args: argparse.Namespace) -> int:
    academy = _open_academy(args)
    try:
        _print_json(academy.reconciliation_summary())
        return 0
    finally:
        academy.close()


def _cmd_academy_edition(args: argparse.Namespace) -> int:
    academy = _open_academy(args)
    try:
        academy.register_map_edition(args.issue_no, args.edition_id, args.note or "")
        _print_json(
            {
                "registered": True,
                "issue_no": args.issue_no,
                "map_edition_id": args.edition_id,
                "note": "新印发号钉住新版；已登记纸卷仍按原印发号处理",
            }
        )
        return 0
    finally:
        academy.close()


# ------------------------------------------------------------------------ room


def _open_room(args: argparse.Namespace) -> RoomNode:
    return RoomNode.open(_rooms_root(Path(args.root)) / args.room)


def _cmd_room_issue(args: argparse.Namespace) -> int:
    room = _open_room(args)
    try:
        result = room.issue_paper(
            caller_ref=args.caller_ref,
            student_id=args.student_id,
            issue_no=args.issue_no,
            roll_no=args.roll_no,
        )
        _print_json(result)
        return 0
    finally:
        room.close()


def _cmd_room_transfer(args: argparse.Namespace) -> int:
    room = _open_room(args)
    try:
        result = room.transfer_out(
            caller_ref=args.caller_ref,
            student_id=args.student_id,
            to_room=args.to_room,
        )
        _print_json(result)
        return 0
    finally:
        room.close()


def _cmd_room_receive(args: argparse.Namespace) -> int:
    room = _open_room(args)
    try:
        result = room.receive_handoff(
            caller_ref=args.caller_ref,
            envelope_path=args.envelope,
        )
        _print_json(result)
        return 0
    finally:
        room.close()


def _cmd_room_status(args: argparse.Namespace) -> int:
    room = _open_room(args)
    try:
        _print_json(room.status())
        return 0
    finally:
        room.close()


def _cmd_room_students(args: argparse.Namespace) -> int:
    room = _open_room(args)
    try:
        _print_json(room.list_students())
        return 0
    finally:
        room.close()


def _cmd_room_rolls(args: argparse.Namespace) -> int:
    room = _open_room(args)
    try:
        _print_json(room.list_rolls())
        return 0
    finally:
        room.close()


def _cmd_room_ledger(args: argparse.Namespace) -> int:
    room = _open_room(args)
    try:
        _print_json(room.ledger_events())
        return 0
    finally:
        room.close()


def _cmd_room_export(args: argparse.Namespace) -> int:
    room = _open_room(args)
    try:
        path = room.export_bundle()
        _print_json({"exported": True, "bundle_path": str(path), "room_id": room.room_id})
        return 0
    finally:
        room.close()


def _cmd_room_handoff_file(args: argparse.Namespace) -> int:
    room = _open_room(args)
    try:
        path = room.get_handoff_file(args.handoff_id)
        _print_json({"handoff_id": args.handoff_id, "file_path": str(path)})
        return 0
    finally:
        room.close()


# --------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="carto-distribution",
        description="Offline exam paper distribution and room handoff subsystem",
    )
    parser.add_argument("--root", default="./distdata", help="distribution data root")
    sub = parser.add_subparsers(dest="group", required=True)

    academy = sub.add_parser("academy", help="academic-affairs node commands")
    asub = academy.add_subparsers(dest="command", required=True)

    p = asub.add_parser("provision", help="register exam and provision every room database")
    p.add_argument("--manifest", required=True, help="exam manifest JSON file")
    p.add_argument("--secret", help="shared HMAC secret (generated if omitted)")
    p.set_defaults(func=_cmd_academy_provision)

    p = asub.add_parser("ingest", help="ingest one room ledger bundle")
    p.add_argument("--bundle", required=True)
    p.set_defaults(func=_cmd_academy_ingest)

    p = asub.add_parser("student", help="reconciliation record for one student")
    p.add_argument("--student-id", required=True)
    p.set_defaults(func=_cmd_academy_student)

    p = asub.add_parser("roll", help="issuance record for one roll number")
    p.add_argument("--roll-no", required=True)
    p.set_defaults(func=_cmd_academy_roll)

    p = asub.add_parser("list", help="all registered students and their states")
    p.set_defaults(func=_cmd_academy_list)

    p = asub.add_parser("anomalies", help="list hard-rule anomalies")
    p.set_defaults(func=_cmd_academy_anomalies)

    p = asub.add_parser("handoffs", help="list handoff chain links")
    p.add_argument("--student-id")
    p.set_defaults(func=_cmd_academy_handoffs)

    p = asub.add_parser("summary", help="reconciliation counts")
    p.set_defaults(func=_cmd_academy_summary)

    p = asub.add_parser("edition", help="register a map edition pinned to a print issue")
    p.add_argument("--issue-no", required=True)
    p.add_argument("--edition-id", required=True)
    p.add_argument("--note", default="")
    p.set_defaults(func=_cmd_academy_edition)

    room = sub.add_parser("room", help="invigilator room node commands")
    rsub = room.add_subparsers(dest="command", required=True)

    p = rsub.add_parser("issue", help="hand one paper to a student")
    p.add_argument("--room", required=True)
    p.add_argument("--caller-ref", required=True, help="调用方编号（幂等键）")
    p.add_argument("--student-id", required=True)
    p.add_argument("--issue-no", required=True)
    p.add_argument("--roll-no", required=True)
    p.set_defaults(func=_cmd_room_issue)

    p = rsub.add_parser("transfer", help="hand an un-issued student to another room")
    p.add_argument("--room", required=True)
    p.add_argument("--caller-ref", required=True)
    p.add_argument("--student-id", required=True)
    p.add_argument("--to-room", required=True)
    p.set_defaults(func=_cmd_room_transfer)

    p = rsub.add_parser("receive", help="accept an incoming handoff envelope file")
    p.add_argument("--room", required=True)
    p.add_argument("--caller-ref", required=True)
    p.add_argument("--envelope", required=True)
    p.set_defaults(func=_cmd_room_receive)

    p = rsub.add_parser("status", help="room counters and database path")
    p.add_argument("--room", required=True)
    p.set_defaults(func=_cmd_room_status)

    p = rsub.add_parser("students", help="list roster/custody rows")
    p.add_argument("--room", required=True)
    p.set_defaults(func=_cmd_room_students)

    p = rsub.add_parser("rolls", help="list physical roll inventory")
    p.add_argument("--room", required=True)
    p.set_defaults(func=_cmd_room_rolls)

    p = rsub.add_parser("ledger", help="dump the append-only room ledger")
    p.add_argument("--room", required=True)
    p.set_defaults(func=_cmd_room_ledger)

    p = rsub.add_parser("export", help="export the independently uploadable ledger bundle")
    p.add_argument("--room", required=True)
    p.set_defaults(func=_cmd_room_export)

    p = rsub.add_parser("handoff-file", help="re-fetch a produced handoff envelope file")
    p.add_argument("--room", required=True)
    p.add_argument("--handoff-id", required=True)
    p.set_defaults(func=_cmd_room_handoff_file)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except DistributionError as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
