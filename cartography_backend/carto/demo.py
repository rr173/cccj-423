"""Runnable end-to-end narrative used by `python -m carto.cli demo`."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from .control import ControlPlane
from .errors import PagerCrash
from .exam import ExamRequest
from .model import CorrectionRequest, MOVE


def _ids(paper) -> dict[str, str]:
    return {item.corner_id: item.cell_id for item in paper.items}


def run_demo(keep: bool = False) -> Path:
    root = Path(tempfile.mkdtemp(prefix="carto-demo-"))
    control = ControlPlane.bootstrap(root)
    print("=" * 72)
    print("学校制图课练习地图后台：双分页器 + 控制端补正 saga 演示")
    print(f"数据目录: {root}")
    print("=" * 72)

    initial = control.build_exam(ExamRequest(cells=["A1", "A2", "B1", "B2"], unit_id="U-PUZZLE"))
    print("\n[1] 初始综合拼图 v0")
    print(f"    格计数: {initial.cell_counts}")
    print(f"    路由: {[(t['cell_id'], t['pager_id']) for t in initial.query_traces]}")
    print(f"    C-ALPHA 初始位置: {_ids(initial)['C-ALPHA']} (pager-a/A1)")

    print("\n[2] 提交跨格补正 C-ALPHA: A1(pager-a) -> B2(pager-b)")
    alpha = control.submit_correction(
        CorrectionRequest("C-ALPHA", MOVE, "A1", "B2", reason="制图坐标跨格"),
        auto_apply=False,
    )
    control.crash_plan.arm("after_data_before_metadata", f"{alpha.corr_id}:target")
    try:
        control.apply_correction(alpha.corr_id)
    except PagerCrash as exc:
        print(f"    模拟 pager-b 在条目写入后、元数据落盘前被杀死: {exc.point}")

    view = control.correction_view(alpha.corr_id)
    print(f"    补正状态={view['correction']['status']} 可辨别阶段={view['phase']}")
    print(f"    阶段说明: {view['phase_label']}")

    waiting = control.build_exam(ExamRequest(cells=["A1", "A2", "B1", "B2"], unit_id="U-PUZZLE"))
    print(f"    等待恢复期间当前试卷版号={waiting.edition_id}，C-ALPHA 仍在 {_ids(waiting)['C-ALPHA']}")
    print("    => 不会拼接未完成的 v1 部分补正")

    print("\n[3] pager-b 恢复前，独立 pager-a 继续处理无关补正 C-GAMMA: A2 -> A1")
    gamma = control.submit_correction(CorrectionRequest("C-GAMMA", MOVE, "A2", "A1"))
    gamma_paper = control.build_exam(ExamRequest(cells=["A1", "A2"], unit_id="U-GEO-1"))
    print(f"    无关补正完成版号={gamma.edition_id}，C-GAMMA -> {_ids(gamma_paper)['C-GAMMA']}")

    print("\n[4] 重启 pager-b 并重跑控制端断点")
    status = control.restart_pager("pager-b")
    print(f"    pager-b 重启: events={status['event_count']} metadata={status['metadata_exists']}")
    recovered_view = control.correction_view(alpha.corr_id)
    print(f"    恢复后阶段={recovered_view['phase']}（孤儿新格条目已从日志重建）")
    control.recover_pending(alpha.corr_id)

    final = control.build_exam(
        ExamRequest(cells=["A1", "A2", "B1", "B2"], unit_id="U-PUZZLE", verify_corr_id=alpha.corr_id)
    )
    locations = _ids(final)
    print(f"    新试卷版号={final.edition_id} 格计数={final.cell_counts}")
    print(f"    C-ALPHA -> {locations['C-ALPHA']} (应 B2)，C-GAMMA -> {locations['C-GAMMA']} (应 A1)")
    print(f"    全卷街口数={len(final.corner_ids())}，唯一街口数={len(set(final.corner_ids()))}")

    old = control.build_exam(ExamRequest(cells=["A1", "A2", "B1", "B2"], issue_no="ISSUE-PRINT-001"))
    old_locations = _ids(old)
    print(f"\n[5] 旧印发号 ISSUE-PRINT-001 仍读 {old.edition_id}")
    print(
        f"    C-ALPHA -> {old_locations['C-ALPHA']} (应 A1)，"
        f"C-GAMMA -> {old_locations['C-GAMMA']} (应 A2)"
    )

    print("\n[6] 删除标记 C-BETA")
    beta = control.submit_correction(CorrectionRequest("C-BETA", "DELETE", "A1", reason="错误标记"))
    new_unit = control.build_exam(ExamRequest(cells=["A1", "A2"], unit_id="U-GEO-1", verify_corr_id=beta.corr_id))
    print(f"    删除后 U-GEO-1 版号={new_unit.edition_id}，A1/A2 街口={new_unit.corner_ids()}")
    old_a1 = control.build_exam(ExamRequest(cells=["A1"], issue_no="ISSUE-PRINT-001"))
    print(f"    旧印发号 A1 仍含: {old_a1.corner_ids()}")

    control.close()
    if keep:
        print(f"\n演示数据已保留: {root}")
    else:
        shutil.rmtree(root, ignore_errors=True)
        print("\n演示完成，临时数据已清理。")
    print("=" * 72)
    return root
