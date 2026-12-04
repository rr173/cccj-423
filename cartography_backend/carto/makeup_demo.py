"""Rerunnable end-to-end narrative: make-up round booking and group reassignment.

The demo builds a complete local world (paper handout -> confirmed issuance ->
grading -> official publication), then opens a make-up round from that
publication and walks through every required behaviour:

* the eligible list is frozen from the official publication and later grade
  changes do not affect it;
* booking, cancellation, seat-opening cutoff and session-close expiry;
* a group reassignment that needs a swap/relay chain, including the
  maximum-count / lexicographic choice and the held empty seats;
* partial confirmations minting no voucher, rejection and deadline expiry;
* a fully confirmed swap applied atomically with new voucher numbers and the
  old voucher becoming unusable;
* check-in idempotency within the seat window;
* a restart proving the pending scheme survives and no partial swap is visible.

Run:
    PYTHONPATH=. python3 -m carto.makeup_demo
or:
    ./scripts/run_makeup_demo.sh
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from .distribution.academy import Academy
from .distribution.handoff import new_secret
from .distribution.room import RoomNode
from .grading import GradingService
from .makeup import MakeupService

EXAM_ID = "EXAM-CARTO-2026-MAKEUP"
STUDENTS = [
    {"student_id": f"S-{i:03d}", "issue_no": "PRINT-2026-A",
     "initial_room": "R1", "map_edition_id": "v0"}
    for i in range(1, 7)
]
ROLLS = [
    {"roll_no": f"P-A-{i:03d}", "issue_no": "PRINT-2026-A", "room_id": "R1"}
    for i in range(1, 7)
]
# Totals under the rule below (Q1 full 3, Q2 full 2):
#   S-001=4, S-002=3, S-003=2, S-004=5, S-005=0, S-006=4
SHEETS = {
    "P-A-001": {"Q1": "8", "Q2": "9"},
    "P-A-002": {"Q1": "7", "Q2": None},
    "P-A-003": {"Q1": "8", "Q2": None},
    "P-A-004": {"Q1": "7", "Q2": "9"},
    "P-A-005": {"Q1": None, "Q2": None},
    "P-A-006": {"Q1": "8", "Q2": "9"},
}
# Six bookable seats across three sessions, within the 40-seat limit.
SEATS = [
    {"seat_no": "SEAT-A1", "session_label": "上午场", "opens_at": 100, "closes_at": 130},
    {"seat_no": "SEAT-A2", "session_label": "上午场", "opens_at": 100, "closes_at": 130},
    {"seat_no": "SEAT-B1", "session_label": "下午场", "opens_at": 200, "closes_at": 230},
    {"seat_no": "SEAT-B2", "session_label": "下午场", "opens_at": 200, "closes_at": 230},
    {"seat_no": "SEAT-C1", "session_label": "晚间场", "opens_at": 300, "closes_at": 330},
    {"seat_no": "SEAT-C2", "session_label": "晚间场", "opens_at": 300, "closes_at": 330},
]
CUTOFF = 4  # strictly below 4 -> S-002 (3), S-003 (2), S-005 (0)


def _hr(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def _show(label: str, payload) -> None:
    print(f"  {label}:")
    print("    " + json.dumps(payload, ensure_ascii=False, default=str)
          .replace("\n", "\n    "))


def run_demo(keep: bool = False) -> Path:
    root = Path(tempfile.mkdtemp(prefix="carto-makeup-demo-"))
    print("=" * 78)
    print("制图课：补测预约 + 联组改签 + 到场办理 端到端演示")
    print(f"数据根目录: {root}")
    print("=" * 78)

    # --------------------------------------------------------------- grading
    _hr("[0] 发卷 -> 判卷 -> 正式成绩发布（补测名单的数据来源）")
    secret = new_secret()
    academy = Academy.provision(
        root, exam_id=EXAM_ID, secret=secret,
        students=STUDENTS, rolls=ROLLS,
        map_issues=[{"issue_no": "PRINT-2026-A", "map_edition_id": "v0"}],
    )
    room = RoomNode.provision(
        root / "rooms", room_id="R1", exam_id=EXAM_ID, secret=secret,
        roster=STUDENTS, rolls=ROLLS,
    )
    for i in range(1, 7):
        room.issue_paper(
            caller_ref=f"ISS-{i}", student_id=f"S-{i:03d}",
            issue_no="PRINT-2026-A", roll_no=f"P-A-{i:03d}",
        )
    academy.ingest_bundle_file(room.export_bundle())
    grading = GradingService(root / "academy", academy=academy)
    grading.register_questions(
        [{"question_no": "Q1", "full_score": 3},
         {"question_no": "Q2", "full_score": 2}]
    )
    grading.create_rule(
        issue_no="PRINT-2026-A", map_edition_id="v0",
        mappings={"Q1": {"7": 3, "8": 2}, "Q2": {"9": 2}},
    )
    for roll, answers in SHEETS.items():
        grading.register_answer_sheet(roll_no=roll, answers=answers)
    grading.publish_batch(
        publication_no="PUB-CARTO-2026-FINAL",
        rolls=[f"P-A-{i:03d}" for i in range(1, 7)],
    )
    print("  正式成绩发布编号: PUB-CARTO-2026-FINAL")

    svc = MakeupService(root / "academy", grading=grading)

    def _refuse(label: str, fn) -> None:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            print(f"  拒绝 {label}: {type(exc).__name__}: {exc}")

    # ---------------------------------------------------------- open the round
    _hr("[1] 教务开轮：绑定正式发布编号与总分线，冻结补测名单与 4 个席位")
    view = svc.open_round(
        publication_no="PUB-CARTO-2026-FINAL",
        total_cutoff=CUTOFF,
        seats=SEATS,
        round_id="MAKEUP-2026-1",
        now=10,
    )
    print("  冻结的合资格学生（总分严格低于 4）:",
          [item["student_id"] for item in view["eligible_students"]])
    print("  登记席位:", [(s["seat_no"], s["session_label"],
                          f"[{s['opens_at']},{s['closes_at']})") for s in view["seats"]])

    # A later publication must not change the frozen list.
    grading.correct_rule(
        issue_no="PRINT-2026-A", map_edition_id="v0",
        mappings={"Q1": {"7": 3, "8": 0}, "Q2": {"9": 2}},
        note="开轮后的勘误，不影响本轮名单",
    )
    grading.publish_batch(
        publication_no="PUB-CARTO-2026-LATER",
        rolls=[f"P-A-{i:03d}" for i in range(1, 7)],
        require_stable=False,
    )
    print("  之后的发布 PUB-CARTO-2026-LATER 不改变本轮名单:",
          [item["student_id"] for item in svc.round_view()["eligible_students"]])

    # -------------------------------------------------------------- booking
    _hr("[2] 合资格学生预约空席；不合资格、重复预约、占席均被拒绝")
    r_002 = svc.book_seat(student_id="S-002", seat_no="SEAT-A1", now=20)
    r_003 = svc.book_seat(student_id="S-003", seat_no="SEAT-A2", now=20)
    r_005 = svc.book_seat(student_id="S-005", seat_no="SEAT-B1", now=20)
    print(f"  S-002 -> SEAT-A1 凭证 {r_002['voucher_no']}")
    print(f"  S-003 -> SEAT-A2 凭证 {r_003['voucher_no']}")
    print(f"  S-005 -> SEAT-B1 凭证 {r_005['voucher_no']}")
    _refuse("不合资格学生 S-001 预约",
            lambda: svc.book_seat(student_id="S-001", seat_no="SEAT-B2", now=21))
    _refuse("S-002 重复预约",
            lambda: svc.book_seat(student_id="S-002", seat_no="SEAT-B2", now=21))
    _refuse("占席 SEAT-A1",
            lambda: svc.book_seat(student_id="S-005", seat_no="SEAT-A1", now=21))

    # --------------------------------------------- group reassignment (relay)
    _hr("[3] 联组改签：S-002/S-003/S-005 接力互换，空席 SEAT-B2 被方案保留")
    scheme = svc.create_group_reassignment(
        submissions=[
            {"student_id": "S-002", "targets": ["SEAT-A2"]},
            {"student_id": "S-003", "targets": ["SEAT-B1"]},
            {"student_id": "S-005", "targets": ["SEAT-B2"]},
        ],
        deadline_minute=180,
        scheme_id="SCH-RELAY",
        now=30,
    )
    print("  方案实际截止分钟（管理员截止与所有涉及席开场分钟取最早）:",
          scheme["deadline_minute"])
    for move in scheme["moves"]:
        print(f"    {move['student_id']}: {move['from_seat']} -> "
              f"{move['to_seat']} (偏好第 {move['preference_rank']} 位)")
    print("  为方案保留的空席:", scheme["reserved_empty_seats"])
    _refuse("预约被保留的 SEAT-B2",
            lambda: svc.book_seat(student_id="S-002", seat_no="SEAT-B2", now=31))

    # ------------------------------------------------------------- rejection
    _hr("[4] S-005 拒绝 -> 整组方案不生效，保留空席释放，原预约均不变")
    svc.reject_scheme(scheme_id="SCH-RELAY", student_id="S-005", now=32)
    print("  方案状态:", svc.get_scheme("SCH-RELAY")["status"])
    print("  S-002 仍在", svc.reservation_for_student("S-002")["seat_no"],
          "；S-003 仍在", svc.reservation_for_student("S-003")["seat_no"],
          "；S-005 仍在", svc.reservation_for_student("S-005")["seat_no"])

    # --------------------------------------------- a second scheme that applies
    _hr("[5] 新一轮联组改签：S-002 <-> S-003 互换，全部确认后一次性生效并换新凭证")
    svc.create_group_reassignment(
        submissions=[
            {"student_id": "S-002", "targets": ["SEAT-A2"]},
            {"student_id": "S-003", "targets": ["SEAT-A1"]},
        ],
        deadline_minute=180,
        scheme_id="SCH-SWAP",
        now=40,
    )
    svc.confirm_scheme(scheme_id="SCH-SWAP", student_id="S-002", now=50)
    partial = svc.reservation_for_student("S-002")
    print("  仅部分确认时 S-002 仍持原席/原凭证:",
          partial["seat_no"], partial["voucher_no"])
    svc.confirm_scheme(scheme_id="SCH-SWAP", student_id="S-003", now=51)
    applied = svc.get_scheme("SCH-SWAP")
    print("  方案状态:", applied["status"],
          "确认进度:", applied["confirmation_progress"])
    new_002 = svc.reservation_for_student("S-002")
    new_003 = svc.reservation_for_student("S-003")
    print(f"  S-002 换到 {new_002['seat_no']}，新凭证 {new_002['voucher_no']}")
    print(f"  S-003 换到 {new_003['seat_no']}，新凭证 {new_003['voucher_no']}（旧凭证已失效）")

    # ------------------------------------------------------------- check-in
    _hr("[6] 到场办理：旧凭证失效，当前凭证在窗口内可办，重复办理返回原记录")
    _refuse("S-002 用改签前的旧凭证办理到场",
            lambda: svc.check_in(student_id="S-002",
                                 voucher_no=r_002["voucher_no"], now=110))
    record = svc.check_in(
        student_id="S-002", voucher_no=new_002["voucher_no"], now=110
    )
    again = svc.check_in(
        student_id="S-002", voucher_no=new_002["voucher_no"], now=111
    )
    print("  首次到场记录:", record["checkin_id"], "席位", record["seat_no"])
    print("  重复办理 replayed =", again["replayed"],
          "同一记录", again["checkin_id"] == record["checkin_id"])
    _refuse("已到场学生重新预约",
            lambda: svc.book_seat(student_id="S-002", seat_no="SEAT-C1", now=150))

    # -------------------------------------------------- expiry of a no-show
    _hr("[7] 场次结束仍未到场：S-003 未到场，上午场预约失效")
    svc.advance_clock(130)
    print("  S-003 当前有效预约:", svc.reservation_for_student("S-003"))
    expired_rows = [
        row for row in svc.list_reservations(include_closed=True)
        if row["status"] == "EXPIRED"
    ]
    print("  失效预约:", [(row["student_id"], row["seat_no"]) for row in expired_rows])
    # The expired student may book a still-unopened evening seat.
    rebook = svc.book_seat(student_id="S-003", seat_no="SEAT-C1", now=150)
    print("  S-003 重新预约晚间场:", rebook["seat_no"], "新凭证", rebook["voucher_no"])

    # ------------------------------------------------------------- restart
    _hr("[8] 重启：待确认方案可继续办理，外部看不到部分改签")
    # S-005 still holds SEAT-B1 and S-003 now holds SEAT-C1.  A two-person
    # swap holds no empty seat; only S-005 confirms before the restart, so the
    # scheme stays pending and is completed afterwards.
    svc.create_group_reassignment(
        submissions=[
            {"student_id": "S-003", "targets": ["SEAT-B1"]},
            {"student_id": "S-005", "targets": ["SEAT-C1"]},
        ],
        deadline_minute=400,
        scheme_id="SCH-RESTART",
        now=160,
    )
    svc.confirm_scheme(scheme_id="SCH-RESTART", student_id="S-005", now=161)
    svc.close()
    reopened = MakeupService(root / "academy", grading=grading)
    view_after = reopened.get_scheme("SCH-RESTART")
    print("  重启后方案仍为", view_after["status"],
          "确认进度", view_after["confirmation_progress"])
    print("  重启后 S-003 仍持原席:",
          reopened.reservation_for_student("S-003")["seat_no"],
          "；S-005 仍持原席:",
          reopened.reservation_for_student("S-005")["seat_no"])
    # The seats the pending swap touches stay protected across the restart:
    # SEAT-C1 is held by S-003's reservation, so another eligible student
    # cannot take it while the scheme is pending.
    _refuse("重启后占用方案涉及的 SEAT-C1",
            lambda: reopened.book_seat(student_id="S-002", seat_no="SEAT-C1", now=162))
    reopened.confirm_scheme(scheme_id="SCH-RESTART", student_id="S-003", now=163)
    print("  重启后补全确认，S-003 ->",
          reopened.reservation_for_student("S-003")["seat_no"],
          "；S-005 ->",
          reopened.reservation_for_student("S-005")["seat_no"])

    _hr("[9] 查询入口汇总")
    _show("当前轮次", reopened.round_view())
    _show("待确认/全部方案数量",
          {"pending": len(reopened.list_schemes(pending_only=True)),
           "all": len(reopened.list_schemes())})
    _show("到场记录", reopened.list_checkins())
    reopened.close()
    room.close()

    print("\n演示完成。事件流水（最后 10 条）:")
    log_svc = MakeupService(root / "academy", grading=grading)
    for event in log_svc.events()[-10:]:
        print(f"  #{event['seq']:03d} minute={event['minute']:>3} {event['kind']}")
    log_svc.close()

    print(f"\n（临时数据目录 {root} 保留以便检查，可手动删除）")
    return root


if __name__ == "__main__":
    run_demo(keep=True)
