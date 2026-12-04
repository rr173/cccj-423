"""Runnable end-to-end narrative for offline paper distribution and handoffs.

The whole scenario runs locally with no network: every exam room is an
autonomous SQLite database under its own directory, handoffs are signed JSON
files moved between room directories, and academic affairs only receives
ledger bundles after the fact, deliberately out of order.

Run:
    PYTHONPATH=. python3 -m carto.distribution.cli --root <dir> ...
or simply:
    PYTHONPATH=. python3 -m carto.distribution.demo
"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..durable import atomic_write_json
from .academy import (
    STATE_CONFIRMED,
    STATE_NO_RECORD,
    STATE_PENDING,
    Academy,
)
from .errors import (
    DistributionError,
    HandoffRejected,
    IdempotencyConflict,
    RuleViolation,
)
from .handoff import new_secret, read_envelope
from .room import RoomNode

EXAM_ID = "EXAM-CARTO-2026-FINAL"


def build_manifest() -> dict:
    """3 rooms, 6 students; print runs pin the map edition at registration."""
    students = [
        {"student_id": "S-001", "issue_no": "PRINT-2026-A", "initial_room": "R1", "map_edition_id": "v0"},
        {"student_id": "S-002", "issue_no": "PRINT-2026-A", "initial_room": "R1", "map_edition_id": "v0"},
        {"student_id": "S-003", "issue_no": "PRINT-2026-B", "initial_room": "R2", "map_edition_id": "v0"},
        {"student_id": "S-004", "issue_no": "PRINT-2026-B", "initial_room": "R2", "map_edition_id": "v0"},
        {"student_id": "S-005", "issue_no": "PRINT-2026-C", "initial_room": "R3", "map_edition_id": "v0"},
        # Never shows up in any ledger -> 未收到发卷记录.
        {"student_id": "S-006", "issue_no": "PRINT-2026-C", "initial_room": "R3", "map_edition_id": "v0"},
    ]
    rolls = [
        {"roll_no": "P-A-001", "issue_no": "PRINT-2026-A", "room_id": "R1"},
        {"roll_no": "P-A-002", "issue_no": "PRINT-2026-A", "room_id": "R1"},
        {"roll_no": "P-B-001", "issue_no": "PRINT-2026-B", "room_id": "R2"},
        {"roll_no": "P-B-002", "issue_no": "PRINT-2026-B", "room_id": "R2"},
        # Spare B roll used by the student moving R2 -> R3.
        {"roll_no": "P-B-003", "issue_no": "PRINT-2026-B", "room_id": "R3"},
        {"roll_no": "P-C-001", "issue_no": "PRINT-2026-C", "room_id": "R3"},
        {"roll_no": "P-C-002", "issue_no": "PRINT-2026-C", "room_id": "R3"},
    ]
    map_issues = [
        {"issue_no": "PRINT-2026-A", "map_edition_id": "v0", "note": "登记时钉住 v0"},
        {"issue_no": "PRINT-2026-B", "map_edition_id": "v0", "note": "登记时钉住 v0"},
        {"issue_no": "PRINT-2026-C", "map_edition_id": "v0", "note": "登记时钉住 v0"},
    ]
    return {"exam_id": EXAM_ID, "students": students, "rolls": rolls, "map_issues": map_issues}


def _hr(title: str) -> None:
    print("\n" + "=" * 76)
    print(title)
    print("=" * 76)


def _expect_error(label: str, expected_type: type, fn) -> None:
    try:
        fn()
    except expected_type as exc:
        print(f"  - 拒绝 {label}: {type(exc).__name__}: {exc}")
        return
    raise AssertionError(f"{label} should have raised {expected_type.__name__}")


def run_demo(keep: bool = False) -> Path:
    root = Path(tempfile.mkdtemp(prefix="carto-dist-demo-"))
    rooms_root = root / "rooms"
    print("=" * 76)
    print("制图课拼图试卷：断网考场发卷 + 换场交接 + 教务事后核对 演示")
    print(f"数据根目录: {root}")
    print("每个考场独立 SQLite、独立目录；考场之间只交换签名 JSON 交接文件")
    print("=" * 76)

    manifest = build_manifest()
    manifest_path = root / "exam-manifest.json"
    atomic_write_json(manifest_path, manifest)
    secret = "demo-secret-" + new_secret()

    _hr("[0] 教务登记：学生/初始考场/指定印发号、各考场实有纸卷，并下发各考场库")
    academy = Academy.provision(
        root,
        exam_id=manifest["exam_id"],
        secret=secret,
        students=manifest["students"],
        rolls=manifest["rolls"],
        map_issues=manifest["map_issues"],
    )
    roster_by_room: dict[str, list] = {}
    for student in manifest["students"]:
        roster_by_room.setdefault(student["initial_room"], []).append(student)
    rolls_by_room: dict[str, list] = {}
    for roll in manifest["rolls"]:
        rolls_by_room.setdefault(roll["room_id"], []).append(roll)
    rooms: dict[str, RoomNode] = {}
    for room_id in sorted(set(roster_by_room) | set(rolls_by_room)):
        rooms[room_id] = RoomNode.provision(
            rooms_root,
            room_id=room_id,
            exam_id=EXAM_ID,
            secret=secret,
            roster=roster_by_room.get(room_id, []),
            rolls=rolls_by_room.get(room_id, []),
        )
        print(f"  - 考场 {room_id} 已独立持久化: {rooms[room_id].db_path}")
    print(f"  登记清单已写入: {manifest_path}")

    _hr("[1] 正常发卷：四项条件同时满足（本考场负责/印发号相符/纸卷在本考场/未发出）")
    result = rooms["R1"].issue_paper(
        caller_ref="CALL-R1-001", student_id="S-001", issue_no="PRINT-2026-A", roll_no="P-A-001"
    )
    print(f"  R1 给 S-001 发 P-A-001 -> {result['status']} event={result['event_id']}")

    _hr("[2] 现场拒绝规则（监考员当场得到明确原因）")
    _expect_error(
        "错印发号",
        RuleViolation,
        lambda: rooms["R1"].issue_paper(
            caller_ref="CALL-R1-002", student_id="S-002",
            issue_no="PRINT-2026-B", roll_no="P-A-002",
        ),
    )
    _expect_error(
        "非本考场库存卷",
        RuleViolation,
        lambda: rooms["R1"].issue_paper(
            caller_ref="CALL-R1-003", student_id="S-002",
            issue_no="PRINT-2026-A", roll_no="P-B-001",
        ),
    )
    _expect_error(
        "同一学生领第二张",
        RuleViolation,
        lambda: rooms["R1"].issue_paper(
            caller_ref="CALL-R1-004", student_id="S-001",
            issue_no="PRINT-2026-A", roll_no="P-A-002",
        ),
    )
    # S-002 is still un-issued; reusing the already-issued roll P-A-001 must
    # fail on roll uniqueness rather than on student state.
    _expect_error(
        "同一卷号再发一次",
        RuleViolation,
        lambda: rooms["R1"].issue_paper(
            caller_ref="CALL-R1-006", student_id="S-002",
            issue_no="PRINT-2026-A", roll_no="P-A-001",
        ),
    )

    _hr("[3] 调用方编号幂等：重启/回复丢失后，同编号同内容取回原结果")
    replay = rooms["R1"].issue_paper(
        caller_ref="CALL-R1-001", student_id="S-001", issue_no="PRINT-2026-A", roll_no="P-A-001"
    )
    print(f"  重放 CALL-R1-001 -> event={replay['event_id']}（与首次一致）")
    _expect_error(
        "同编号不同内容",
        IdempotencyConflict,
        lambda: rooms["R1"].issue_paper(
            caller_ref="CALL-R1-001", student_id="S-002",
            issue_no="PRINT-2026-A", roll_no="P-A-002",
        ),
    )
    # S-002 then collects their own (different) roll normally.
    rooms["R1"].issue_paper(
        caller_ref="CALL-R1-005", student_id="S-002", issue_no="PRINT-2026-A", roll_no="P-A-002"
    )
    print("  S-002 正常领到另一张 P-A-002（一生一卷、一卷一发互不冲突）")

    _hr("[4] 换场：R2 把未领卷的 S-003 交给 R3，R2 此后停发；R3 接收并用自己库存发卷")
    transfer = rooms["R2"].transfer_out(
        caller_ref="CALL-R2-010", student_id="S-003", to_room="R3"
    )
    handoff_path = Path(transfer["file_path"])
    print(f"  R2 生成交接文件: {handoff_path.name} handoff_id={transfer['handoff_id']}")
    _expect_error(
        "交出后 R2 再给该生发卷",
        RuleViolation,
        lambda: rooms["R2"].issue_paper(
            caller_ref="CALL-R2-011", student_id="S-003",
            issue_no="PRINT-2026-B", roll_no="P-B-001",
        ),
    )
    receive = rooms["R3"].receive_handoff(
        caller_ref="CALL-R3-010", envelope_path=handoff_path
    )
    print(f"  R3 接收交接 -> {receive['status']} 现由 R3 负责 S-003")
    issued_r3 = rooms["R3"].issue_paper(
        caller_ref="CALL-R3-011", student_id="S-003", issue_no="PRINT-2026-B", roll_no="P-B-003"
    )
    print(f"  R3 用本考场库存发卷: {issued_r3['roll_no']} event={issued_r3['event_id']}")

    _hr("[5] 旧交接文件再次送达不能恢复已交出的发卷资格")
    _expect_error(
        "同一交接重复接收",
        HandoffRejected,
        lambda: rooms["R3"].receive_handoff(
            caller_ref="CALL-R3-012", envelope_path=handoff_path
        ),
    )
    # Re-delivery with a fresh caller ref is still rejected by handoff_id dedup.
    _expect_error(
        "换调用方编号重送旧文件",
        HandoffRejected,
        lambda: rooms["R3"].receive_handoff(
            caller_ref="CALL-R3-099", envelope_path=handoff_path
        ),
    )

    _hr("[6] 多级换场链：R3 再把 S-004（先 R2->R3）交回到 R2，链条可继续延伸")
    t1 = rooms["R2"].transfer_out(caller_ref="CALL-R2-020", student_id="S-004", to_room="R3")
    rooms["R3"].receive_handoff(caller_ref="CALL-R3-020", envelope_path=t1["file_path"])
    t2 = rooms["R3"].transfer_out(caller_ref="CALL-R3-021", student_id="S-004", to_room="R2")
    print(
        f"  R2 -> R3: {t1['handoff_id']}；R3 -> R2: {t2['handoff_id']}"
        f"（前驱交接={t2['previous_handoff_id']}）"
    )
    rooms["R2"].receive_handoff(caller_ref="CALL-R2-021", envelope_path=t2["file_path"])
    # At R3 the chain head for S-004 is now t2. Re-delivering the older t1
    # envelope (which does target R3) must fail the chain-head check.
    _expect_error(
        "过期链条交接被拒（旧文件不能恢复资格）",
        HandoffRejected,
        lambda: rooms["R3"].receive_handoff(
            caller_ref="CALL-R3-099", envelope_path=t1["file_path"]
        ),
    )
    rooms["R2"].issue_paper(
        caller_ref="CALL-R2-022", student_id="S-004", issue_no="PRINT-2026-B", roll_no="P-B-002"
    )
    print("  S-004 经 R2->R3->R2 后在 R2 领到 P-B-002")

    _hr("[7] 发卷与换场争用同一学生：至多一项成功，其他学生不受影响")
    barrier = threading.Event()

    def issue_race() -> str:
        barrier.wait(timeout=5)
        try:
            rooms["R3"].issue_paper(
                caller_ref="CALL-RACE-ISSUE", student_id="S-005",
                issue_no="PRINT-2026-C", roll_no="P-C-001",
            )
            return "issued"
        except DistributionError as exc:
            return f"rejected:{type(exc).__name__}"

    def transfer_race() -> str:
        barrier.wait(timeout=5)
        try:
            rooms["R3"].transfer_out(
                caller_ref="CALL-RACE-TRANSFER", student_id="S-005", to_room="R1"
            )
            return "transferred"
        except DistributionError as exc:
            return f"rejected:{type(exc).__name__}"

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(issue_race)
        f2 = pool.submit(transfer_race)
        barrier.set()
        outcomes = {f1.result(), f2.result()}
    print(f"  争用结果: {sorted(outcomes)}（恰一个成功）")
    assert outcomes & {"issued", "transferred"}, outcomes
    assert any(item.startswith("rejected") for item in outcomes), outcomes
    # An unrelated student's reads are never blocked by the per-student race.
    assert rooms["R3"].student_view("S-006")["student_id"] == "S-006"
    print("  未涉及学生 S-006 的查询/登记状态不受影响")
    print(f"  S-005 最终状态: {rooms['R3'].student_view('S-005')['custody']}")

    _hr("[8] 篡改交接文件会被校验和/HMAC 拒绝")
    envelope = read_envelope(handoff_path)
    tampered = envelope.to_dict()
    tampered["to_room"] = "R1"
    bad_path = root / "tampered-handoff.json"
    atomic_write_json(bad_path, tampered)
    # Reuse R3 identity in an isolated copy to keep the demo non-destructive.
    fresh_room_dir = root / "rooms" / "R3-tamper-check"
    shutil.copytree(rooms_root / "R3", fresh_room_dir)
    tamper_node = RoomNode.open(fresh_room_dir)
    try:
        _expect_error(
            "篡改信封",
            HandoffRejected,
            lambda: tamper_node.receive_handoff(
                caller_ref="CALL-TAMPER-1", envelope_path=bad_path
            ),
        )
    finally:
        tamper_node.close()

    _hr("[9] 监考端重启：重新打开各自数据库，状态完整、可继续操作/取交接文件")
    for room_id, node in list(rooms.items()):
        node.close()
        rooms[room_id] = RoomNode.open(rooms_root / room_id)
    refetched = rooms["R2"].get_handoff_file(t1["handoff_id"])
    print(f"  重启后取回交接文件: {refetched}（存在={refetched.exists()}）")
    print(f"  R2 重启后流水条数: {len(rooms['R2'].ledger_events())}")

    _hr("[10] 各考场独立上交流水；教务端乱序接收，先看到缺依据的发卷 -> 待核")
    bundles = {room_id: node.export_bundle() for room_id, node in rooms.items()}
    for room_id, path in sorted(bundles.items()):
        print(f"  {room_id} 导出: {path.name}")

    # Deliberately ingest R3 (contains the S-003 issuance) before R2's handoff.
    first = academy.ingest_bundle_file(bundles["R3"])
    print(f"  先收 R3: 新事件 {first['events_inserted']} 条")
    record = academy.student_record("S-003")
    print(f"  S-003 状态={record['issuance']['state']}（{record['issuance']['state_label']}）"
          f" 原因={record['issuance']['reason']}")
    assert record["issuance"]["state"] == STATE_PENDING

    _hr("[11] 先前交接补到后自动确认：学生/卷号/印发号/发卷考场/换场经过齐全")
    academy.ingest_bundle_file(bundles["R2"])
    academy.ingest_bundle_file(bundles["R1"])
    record = academy.student_record("S-003")
    issuance = record["issuance"]
    print(f"  S-003 状态={issuance['state']}（{issuance['state_label']}）")
    print(f"    卷号={issuance['roll_no']} 印发号={issuance['issue_no']} "
          f"实际发卷考场={issuance['room_id']} 地图版={issuance['map_edition_id']}")
    print(f"    换场经过: {json.dumps(issuance['handoff_path'], ensure_ascii=False)}")
    assert issuance["state"] == STATE_CONFIRMED

    s4 = academy.student_record("S-004")["issuance"]
    print(f"  S-004 多级换场后状态={s4['state']}，链条长度={len(s4['handoff_path'])}")
    assert s4["state"] == STATE_CONFIRMED

    _hr("[12] 重传/乱序不能制造第二次发卷或改掉已确认结果")
    before = academy.student_record("S-001")
    again = academy.ingest_bundle_file(bundles["R1"])
    after = academy.student_record("S-001")
    print(f"  重传 R1 流水: 新事件 {again['events_inserted']} 条、重复 {again['events_duplicate']} 条")
    assert again["events_inserted"] == 0
    assert before["issuance"]["state"] == after["issuance"]["state"] == STATE_CONFIRMED
    assert before["issuance"]["winning_event_uid"] == after["issuance"]["winning_event_uid"]
    print("  S-001 已确认结果未被修改")

    _hr("[13] 地图补正后新印发号用新版；手里的纸卷仍按登记时钉住的版处理")
    academy.register_map_edition("PRINT-2027-NEW", "v9", note="补正后的新版印发号")
    pinned = academy.student_record("S-001")["issuance"]["map_edition_id"]
    print(f"  已登记纸卷钉住的地图版仍是: {pinned}（不随后续补正变化）")

    _hr("[14] 教务核对总览：已确认/待核/异常/未收到发卷记录")
    summary = academy.reconciliation_summary()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    no_record = academy.student_record("S-006")
    print(f"  S-006: {no_record['issuance']['state_label']}")
    assert no_record["issuance"]["state"] == STATE_NO_RECORD
    print(f"  按卷号核对 P-B-003: 发卷事件数={academy.roll_record('P-B-003')['issued_count']}")
    anomalies = academy.list_anomalies()
    print(f"  当前异常条数: {len(anomalies)}（本主流程无硬性违规；异常规则由自动化测试覆盖）")
    academy.close()
    for node in rooms.values():
        node.close()

    print("\n" + "-" * 76)
    print(f"演示完成，数据保留在: {root}")
    print("复跑入口: PYTHONPATH=. python3 -m carto.distribution.demo")
    print("CLI 总览: PYTHONPATH=. python3 -m carto.distribution.cli --help")
    print("-" * 76)
    return root


if __name__ == "__main__":
    run_demo()
