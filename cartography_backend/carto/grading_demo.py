"""Rerunnable end-to-end narrative: paper handout -> grading -> erratum ->
review -> result publication.

The map/handout part is real: three independent room databases hand out paper
rolls (and one student is moved between rooms), academic affairs ingests the
signed ledger bundles and confirms issuances.  Only then does grading start.

Run:
    PYTHONPATH=. python3 -m carto.grading_demo
or:
    ./scripts/run_grading_demo.sh
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from .distribution.academy import Academy
from .distribution.handoff import new_secret
from .distribution.room import RoomNode
from .durable import atomic_write_json
from .grading import GradingService

EXAM_ID = "EXAM-CARTO-2026-GRADE"
STUDENTS = [
    {"student_id": "S-001", "issue_no": "PRINT-2026-A", "initial_room": "R1", "map_edition_id": "v0"},
    {"student_id": "S-002", "issue_no": "PRINT-2026-A", "initial_room": "R1", "map_edition_id": "v0"},
    {"student_id": "S-003", "issue_no": "PRINT-2026-B", "initial_room": "R2", "map_edition_id": "v0"},
]
ROLLS = [
    {"roll_no": "P-A-001", "issue_no": "PRINT-2026-A", "room_id": "R1"},
    {"roll_no": "P-A-002", "issue_no": "PRINT-2026-A", "room_id": "R1"},
    {"roll_no": "P-B-001", "issue_no": "PRINT-2026-B", "room_id": "R2"},
    {"roll_no": "P-B-003", "issue_no": "PRINT-2026-B", "room_id": "R3"},
]
# Question catalog: fixed question numbers with integer full scores.
QUESTIONS = [
    {"question_no": "Q1", "full_score": 5},
    {"question_no": "Q2", "full_score": 4},
    {"question_no": "Q3", "full_score": 3},
]
# Original sheets: cell numbers ("格号"); None = blank answer.
SHEETS = {
    "P-A-001": {"Q1": "7", "Q2": "8", "Q3": None},
    "P-A-002": {"Q1": "9", "Q2": "8", "Q3": "10"},
    "P-B-001": {"Q1": "7", "Q2": "9", "Q3": "10"},
    "P-B-003": {"Q1": "11", "Q2": "8", "Q3": None},
}


def _hr(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def _expect(label: str, expected: type, fn) -> None:
    try:
        fn()
    except expected as exc:
        print(f"  拒绝 {label}: {type(exc).__name__}: {exc}")
        return
    raise AssertionError(f"{label} should have raised {expected.__name__}")


def run_demo(keep: bool = False) -> Path:
    root = Path(tempfile.mkdtemp(prefix="carto-grading-demo-"))
    secret = new_secret()
    print("=" * 78)
    print("制图课：纸卷答案录入 -> 判卷 -> 勘误 -> 复核 -> 成绩发布 演示")
    print(f"数据根目录: {root}")
    print("=" * 78)

    _hr("[0] 考场登记/发卷（模拟纸卷实发，之后教务才可判卷）")
    academy = Academy.provision(
        root, exam_id=EXAM_ID, secret=secret,
        students=STUDENTS, rolls=ROLLS,
        map_issues=[
            {"issue_no": "PRINT-2026-A", "map_edition_id": "v0"},
            {"issue_no": "PRINT-2026-B", "map_edition_id": "v0"},
        ],
    )
    roster_by_room: dict[str, list] = {}
    for student in STUDENTS:
        roster_by_room.setdefault(student["initial_room"], []).append(student)
    rolls_by_room: dict[str, list] = {}
    for roll in ROLLS:
        rolls_by_room.setdefault(roll["room_id"], []).append(roll)
    rooms: dict[str, RoomNode] = {}
    for room_id in sorted(set(roster_by_room) | set(rolls_by_room)):
        rooms[room_id] = RoomNode.provision(
            root / "rooms", room_id=room_id, exam_id=EXAM_ID, secret=secret,
            roster=roster_by_room.get(room_id, []),
            rolls=rolls_by_room.get(room_id, []),
        )
        print(f"  考场 {room_id} 独立库: {rooms[room_id].db_path}")

    rooms["R1"].issue_paper(
        caller_ref="C-R1-1", student_id="S-001", issue_no="PRINT-2026-A", roll_no="P-A-001"
    )
    rooms["R1"].issue_paper(
        caller_ref="C-R1-2", student_id="S-002", issue_no="PRINT-2026-A", roll_no="P-A-002"
    )
    print("  R1 发出 P-A-001(S-001)、P-A-002(S-002)")
    transfer = rooms["R2"].transfer_out(caller_ref="C-R2-1", student_id="S-003", to_room="R3")
    rooms["R3"].receive_handoff(caller_ref="C-R3-1", envelope_path=transfer["file_path"])
    rooms["R3"].issue_paper(
        caller_ref="C-R3-2", student_id="S-003", issue_no="PRINT-2026-B", roll_no="P-B-003"
    )
    print("  S-003 换场 R2->R3 后由 R3 发出 P-B-003")
    # R2 never issued: P-B-001 stays in R2 inventory (nobody receives it).

    _hr("[1] 各考场独立上交流水，教务乱序摄入并确认发卷")
    bundles = {room_id: node.export_bundle() for room_id, node in rooms.items()}
    for room_id in ("R3", "R2", "R1"):
        result = academy.ingest_bundle_file(bundles[room_id])
        print(f"  摄入 {room_id}: 新事件 {result['events_inserted']} 条")
    for roll in ("P-A-001", "P-A-002", "P-B-003"):
        confirmed = academy.confirmed_issuance(roll)
        print(
            f"  {roll} -> 学生 {confirmed['student_id']}、印发号 {confirmed['issue_no']}、"
            f"地图版 {confirmed['map_edition_id']}"
        )

    grading = GradingService(root / "academy", academy=academy)
    try:
        _hr("[2] 教务录入固定题号与满分，登记原始答卷（允许空答、同卷只登记一次）")
        grading.register_questions(QUESTIONS)
        print(f"  题目: {[(q['question_no'], q['full_score']) for q in grading.questions()]}")
        for roll_no, answers in SHEETS.items():
            result = grading.register_answer_sheet(roll_no=roll_no, answers=answers)
            print(f"  {roll_no}: {json.dumps(result['answers'], ensure_ascii=False)}")
        replay = grading.register_answer_sheet(
            roll_no="P-A-001", answers=SHEETS["P-A-001"], caller_ref="REPLAY-1"
        )
        print(f"  原样重送 P-A-001 -> replayed={replay['replayed']}（取回已有登记）")
        _expect(
            "同卷号不同内容",
            Exception,
            lambda: grading.register_answer_sheet(
                roll_no="P-A-001", answers={"Q1": "99"}
            ),
        )
        # Sheet may arrive before issuance is confirmed: use P-B-001, whose
        # handout never happened (nobody got it) -> registration is allowed,
        # scoring is not.
        grading.register_answer_sheet(roll_no="P-B-001", answers=SHEETS["P-B-001"])
        print("  P-B-001 答卷已先登记（纸卷尚未实际发给学生）")

        _hr("[3] 每个印发号+地图版一套规则；未列格号与空答计零分")
        rule = grading.create_rule(
            issue_no="PRINT-2026-A", map_edition_id="v0",
            mappings={"Q1": {"7": 5, "8": 2, "9": 1}, "Q2": {"8": 4, "9": 2}, "Q3": {"10": 3}},
        )
        print(f"  规则 {rule['rule_id']}: {json.dumps(rule['mappings'], ensure_ascii=False)}")
        grading.create_rule(
            issue_no="PRINT-2026-B", map_edition_id="v0",
            mappings={"Q1": {"7": 5, "11": 1}, "Q2": {"8": 4, "9": 2}, "Q3": {"10": 3}},
        )
        for roll in ("P-A-001", "P-A-002"):
            preview = grading.grade_sheet(roll)
            print(
                f"  {roll} 自查: "
                + ", ".join(
                    f"{i['question_no']}={i['actual_score']}/{i['question_full_score']}"
                    for i in preview["items"]
                )
                + f" 总分 {preview['total_score']}"
            )

        _hr("[4] 待确认发卷的卷号不能出正式成绩")
        _expect(
            "未确认发卷的成绩单",
            Exception,
            lambda: grading.grade_sheet("P-B-001"),
        )

        _hr("[5] 老师就一份答卷的某一题提出复核，看到原答案/满分/自动给分")
        review = grading.request_review(roll_no="P-A-001", question_no="Q2")
        print(
            f"  复核 {review['round_id']}: 原答案={review['original_answer']} "
            f"满分={review['full_score']} 自动给分={review['automatic_score']} "
            f"状态={review['status']}"
        )
        _expect(
            "同卷同题第二轮待裁定复核",
            Exception,
            lambda: grading.request_review(roll_no="P-A-001", question_no="Q2"),
        )
        _expect(
            "待裁定期间出正式成绩",
            Exception,
            lambda: grading.publish_batch(publication_no="PUB-A-001", rolls=["P-A-001"]),
        )

        _hr("[6] 勘误：更正另一份答卷该题（Q1）的给分；原规则仍可按 rule_id 查询")
        correction = grading.correct_rule(
            issue_no="PRINT-2026-A", map_edition_id="v0",
            mappings={"Q1": {"7": 5, "8": 2, "9": 4}},
            note="Q1 格号 9 的给分由 1 更正为 4（P-A-002 的答案）",
        )
        old = grading.rule_view(correction["old_rule_id"])
        print(f"  新规则 {correction['rule']['rule_id']}；旧规则 {old['rule_id']} 查询结果:")
        print(f"    旧 Q1 映射: {json.dumps(old['mappings']['Q1'], ensure_ascii=False)}")
        print(
            f"  勘误 {correction['erratum']['erratum_id']} 改变了题 "
            f"{correction['erratum']['changed_question_nos']}、作废复核 "
            f"{correction['erratum']['voided_round_ids']}"
        )
        print(f"  P-A-001 的 Q2 复核状态: {grading.review_view(review['round_id'])['status']}")

        _hr("[7] 只改该题（Q2）其他答案的给分时，这份答卷的复核照常有效")
        grading.correct_rule(
            issue_no="PRINT-2026-A", map_edition_id="v0",
            mappings={"Q2": {"8": 4, "9": 1}},
            note="Q2 格号 9 的给分下调，P-A-001 的答案（格号 8）不变",
        )
        print(
            f"  P-A-001 的 Q2 复核仍为 "
            f"{grading.review_view(review['round_id'])['status']}"
        )
        reviewed = grading.decide_review(
            round_id=review["round_id"], score=3, decided_by="teacher",
            note="该轮复核裁定 Q2 实际得 3 分（可低于自动给分）",
        )
        print(f"  裁定 {reviewed['round_id']} 实际得分={reviewed['decided_score']}")

        _hr("[8] 勘误改变了该题（Q2）满分后，原裁定作废，须重新复核")
        grading.correct_rule(
            issue_no="PRINT-2026-A", map_edition_id="v0",
            full_scores={"Q2": 5},
            note="Q2 满分由 4 更正为 5",
        )
        voided = grading.review_view(review["round_id"])
        print(f"  {voided['round_id']} 状态={voided['status']}（{voided['status_label']}）")
        _expect(
            "已作废复核的迟到裁定",
            Exception,
            lambda: grading.decide_review(
                round_id=review["round_id"], score=4, decided_by="teacher"
            ),
        )
        # Even restoring the old full score doesn't revive the old decision.
        grading.correct_rule(
            issue_no="PRINT-2026-A", map_edition_id="v0",
            full_scores={"Q2": 4},
            note="改回原满分；但原裁定已作废，仍须基于现行规则重新复核",
        )
        print(f"  改回满分后状态仍为: {grading.review_view(review['round_id'])['status']}")
        reopened = grading.reopen_review(roll_no="P-A-001", question_no="Q2")
        print(
            f"  重开新一轮 {reopened['round_id']}: 满分={reopened['full_score']} "
            f"自动给分={reopened['automatic_score']}"
        )
        decided = grading.decide_review(
            round_id=reopened["round_id"], score=2, decided_by="teacher",
            note="依据现行规则重新裁定实际得分",
        )
        print(f"  裁定 {decided['round_id']} 实际得分={decided['decided_score']}")

        _hr("[9] 分次准备一批成绩，期间仍受理规则更正和复核")
        batch = grading.prepare_batch(rolls=["P-A-001"], publication_no="PUB-A-2026-1")
        print(f"  批 {batch['batch_id']} 第一批: {batch['rolls']}")
        grading.prepare_batch(
            rolls=["P-A-002"], publication_no="PUB-A-2026-1", batch_id=batch["batch_id"]
        )
        print(f"  批 {batch['batch_id']} 追加后: {grading.batch_view(batch['batch_id'])['rolls']}")
        # A rule change that affects the *prepared basis* of P-A-002:
        grading.correct_rule(
            issue_no="PRINT-2026-A", map_edition_id="v0",
            mappings={"Q1": {"7": 5, "8": 2, "9": 2}},
            note="格号 9 的给分再改（影响 P-A-002 的自动得分）",
        )
        _expect(
            "依据已变化却仍按原依据发布",
            Exception,
            lambda: grading.publish_batch(publication_no="PUB-A-2026-1"),
        )

        _hr("[10] 按现行规则重备并发布整批，冻结分项/总分/规则/复核依据")
        grading.prepare_batch(
            rolls=["P-A-001", "P-A-002"],
            publication_no="PUB-A-2026-1",
            batch_id=batch["batch_id"],
        )
        published = grading.publish_batch(publication_no="PUB-A-2026-1")
        print(f"  发布编号 {published['publication_no']}（批 {published['batch_id']}）")
        for roll in published["rolls"]:
            detail = published["details"][roll]
            print(
                f"    {roll} 学生={detail['student_id']} 规则={detail['rule_id']} "
                f"总分={detail['total_score']}/{detail['item_max_total']}"
            )
            for item in detail["items"]:
                print(
                    f"      {item['question_no']}: 答案={item['answer_cell']} "
                    f"满分={item['question_full_score']} 自动={item['automatic_score']} "
                    f"实际={item['actual_score']} 依据={item['source']}"
                )
        print(f"  整批合计: {json.dumps(published['totals'], ensure_ascii=False)}")

        _hr("[11] 与本批无关的更正/复核不阻止发布；发布后快照不可变")
        _expect(
            "重复使用发布编号",
            Exception,
            lambda: grading.publish_batch(publication_no="PUB-A-2026-1"),
        )
        grading.correct_rule(
            issue_no="PRINT-2026-B", map_edition_id="v0",
            mappings={"Q1": {"7": 5, "11": 3}},
            note="B 印发号的规则与 A 批无关",
        )
        print(f"  B 印发号勘误后，PUB-A-2026-1 查询仍返回原快照: {grading.publication_view('PUB-A-2026-1')['checksum'][:16]}…")

        _hr("[12] 重启后上一编号仍可查，未发布的准备批次不可见")
        grading.close()
        grading = GradingService(root / "academy")
        print(
            f"  重开后按发布编号查询: {grading.publication_view('PUB-A-2026-1')['publication_no']} "
            f"卷数={grading.publication_view('PUB-A-2026-1')['totals']['roll_count']}"
        )
        _expect(
            "查询未发布编号",
            Exception,
            lambda: grading.publication_view("PUB-NOT-YET"),
        )

        _hr("[13] B 印发号另发一批；待裁定的题阻止正式成绩")
        s3 = grading.grade_sheet("P-B-003")
        print(
            f"  P-B-003 自查: "
            + ", ".join(f"{i['question_no']}={i['actual_score']}" for i in s3["items"])
            + f" 总分 {s3['total_score']}"
        )
        nd = grading.request_review(roll_no="P-B-003", question_no="Q1")
        print(f"  老师提出复核 {nd['round_id']}（待裁定）")
        _expect(
            "待裁定题出正式成绩",
            Exception,
            lambda: grading.publish_batch(publication_no="PUB-B-2026-1", rolls=["P-B-003"]),
        )
        decided_b = grading.decide_review(
            round_id=nd["round_id"], score=3, decided_by="teacher"
        )
        published_b = grading.publish_batch(
            publication_no="PUB-B-2026-1", rolls=["P-B-003"]
        )
        print(
            f"  裁定后发布 PUB-B-2026-1: 实际得分="
            f"{published_b['details']['P-B-003']['items'][0]['actual_score']} 来源="
            f"{published_b['details']['P-B-003']['items'][0]['source']}"
        )
        print(f"  （{decided_b['round_id']} 已裁定，正式发布成功）")

        manifest_path = root / "grading-demo-summary.json"
        atomic_write_json(
            manifest_path,
            {
                "exam_id": EXAM_ID,
                "questions": grading.questions(),
                "publication": grading.publication_view("PUB-A-2026-1"),
                "second_publication": grading.publication_view("PUB-B-2026-1"),
                "errata": grading.errata_for("PRINT-2026-A", "v0"),
                "rules": grading.rules_for("PRINT-2026-A", "v0"),
            },
        )
        print(f"\n  汇总快照已写入: {manifest_path}")
    finally:
        grading.close()
        for node in rooms.values():
            node.close()

    print("\n" + "-" * 78)
    print(f"演示完成，数据保留在: {root}")
    print("复跑入口: PYTHONPATH=. python3 -m carto.grading_demo")
    print("HTTP 入口: PYTHONPATH=. python3 -m carto.grading_server --root ./distdata")
    print("-" * 78)
    return root


if __name__ == "__main__":
    run_demo()
