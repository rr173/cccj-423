#!/usr/bin/env bash
#
# 可复跑：纸卷答案录入 -> 判卷 -> 勘误 -> 复核 -> 成绩发布。
# 纯本地、无网络，只用 Python 标准库；数据写在临时目录，结束后删除。
#
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"
export PYTHONPATH="$ROOT_DIR"

echo "== [A] 叙事演示：纸卷答案录入 -> 判卷 -> 勘误 -> 复核 -> 成绩发布 =="
PYTHONPATH="$ROOT_DIR" python3 -m carto.grading_demo

echo
echo "== [B] CLI 全链路（同一数据根，先用发卷子系统模拟纸卷实发） =="
DATA="$(mktemp -d -t carto-grading-cli-XXXXXX)"
trap 'rm -rf "$DATA"' EXIT

DIST="python3 -m carto.distribution.cli"
GRADE="python3 -m carto.grading_cli"

echo "[1] 教务登记清单、下发各考场库（发卷子系统）"
$DIST --root "$DATA" academy provision \
  --manifest examples/distribution-manifest.json --secret local-grading-secret >/dev/null

echo "[2] 考场实发纸卷（S-001 领 PRINT-2026-A / P-A-001）"
$DIST --root "$DATA" room issue --room R1 --caller-ref ISSUE-1 \
  --student-id S-001 --issue-no PRINT-2026-A --roll-no P-A-001 >/dev/null
BUNDLE="$($DIST --root "$DATA" room export --room R1 \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["bundle_path"])')"
$DIST --root "$DATA" academy ingest --bundle "$BUNDLE" >/dev/null

echo "[3] 教务登记题目与原始答卷（同卷只登记一次，原样重送取回原登记）"
$GRADE --root "$DATA" questions --spec 'Q1:5,Q2:4,Q3:3' >/dev/null
$GRADE --root "$DATA" sheet register --roll-no P-A-001 \
  --answers '{"Q1":"7","Q2":"8","Q3":null}' >/dev/null
$GRADE --root "$DATA" sheet register --roll-no P-A-001 \
  --answers '{"Q1":"7","Q2":"8","Q3":null}' \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print("   重送取回已有登记 replayed=", r["replayed"])'
set +e
$GRADE --root "$DATA" sheet register --roll-no P-A-001 --answers '{"Q1":"99"}' >/dev/null 2>&1
rc=$?
set -e
[ "$rc" -eq 2 ] && echo "   同卷号不同内容按预期拒绝 (exit=$rc)"

echo "[4] 建立该项印发号+地图版规则；未列格号与空答计零分"
$GRADE --root "$DATA" rule create --issue-no PRINT-2026-A --edition v0 \
  --mappings '{"Q1":{"7":5,"8":2},"Q2":{"8":4},"Q3":{"10":3}}' >/dev/null
$GRADE --root "$DATA" score --roll-no P-A-001

echo "[5] 复核 -> 裁定 -> 勘误改变该题满分 -> 原裁定作废（改回也不复活） -> 重开 -> 再裁定"
ROUND="$($GRADE --root "$DATA" review request --roll-no P-A-001 --question Q2 \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["round_id"])')"
$GRADE --root "$DATA" review decide --round-id "$ROUND" --score 4 --by teacher >/dev/null
$GRADE --root "$DATA" rule correct --issue-no PRINT-2026-A --edition v0 \
  --full-scores '{"Q2":5}' --note "Q2 满分更正" >/dev/null
$GRADE --root "$DATA" rule correct --issue-no PRINT-2026-A --edition v0 \
  --full-scores '{"Q2":4}' --note "再改回原满分" >/dev/null
echo "   旧规则仍可查:"
$GRADE --root "$DATA" rule show --rule-id RULE-PRINT-2026-A-v0-v1 \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print("     ", r["rule_id"], r["full_scores"])'
set +e
$GRADE --root "$DATA" review decide --round-id "$ROUND" --score 3 --by teacher >/dev/null 2>&1
rc=$?
set -e
[ "$rc" -eq 2 ] && echo "   已作废复核的迟到裁定按预期拒绝 (exit=$rc)"
NEW="$($GRADE --root "$DATA" review reopen --round-id "$ROUND" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["round_id"])')"
$GRADE --root "$DATA" review decide --round-id "$NEW" --score 2 --by teacher >/dev/null
echo "   重开 $NEW 并裁定 2 分"

echo "[6] 分次准备一批成绩 -> 依据变化时严格发布被拒 -> 按现行依据重备并发布"
BATCH="$($GRADE --root "$DATA" batch prepare --publication-no PUB-A-2026-1 \
  --rolls P-A-001 | python3 -c 'import json,sys; print(json.load(sys.stdin)["batch_id"])')"
$GRADE --root "$DATA" rule correct --issue-no PRINT-2026-A --edition v0 \
  --mappings '{"Q1":{"7":3,"8":2}}' --note "P-A-001 答案格号 7 的给分改变" >/dev/null
set +e
$GRADE --root "$DATA" publish --publication-no PUB-A-2026-1 >/dev/null 2>&1
rc=$?
set -e
[ "$rc" -eq 2 ] && echo "   依据已变化的严格发布按预期拒绝 (exit=$rc)"
$GRADE --root "$DATA" batch prepare --publication-no PUB-A-2026-1 \
  --rolls P-A-001 --batch-id "$BATCH" >/dev/null
$GRADE --root "$DATA" publish --publication-no PUB-A-2026-1 \
  | python3 -c 'import json,sys; p=json.load(sys.stdin); print("   发布", p["publication_no"], p["totals"])'

echo "[7] 按原发布编号查回当时的成绩"
$GRADE --root "$DATA" publication --publication-no PUB-A-2026-1 \
  | python3 -c '
import json,sys
p=json.load(sys.stdin)
print("   ", p["publication_no"], "rolls=", list(p["rolls"]), "totals=", p["totals"])
print("    P-A-001 items=", [(i["question_no"], i["actual_score"], i["source"]) for i in p["details"]["P-A-001"]["items"]])
'
set +e
$GRADE --root "$DATA" publication --publication-no PUB-NOT-YET >/dev/null 2>&1
rc=$?
set -e
[ "$rc" -eq 2 ] && echo "   未发布编号按预期查不到 (exit=$rc)"

echo
echo "CLI 复跑用例全部完成。"
