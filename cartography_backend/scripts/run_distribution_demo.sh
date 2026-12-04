#!/usr/bin/env bash
#
# Fully offline, rerunnable CLI walk-through of paper distribution + room
# handoff + academic reconciliation.  No network is used: room databases are
# independent SQLite files and handoffs are signed JSON files copied between
# room directories.
#
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"
export PYTHONPATH="$ROOT_DIR"
PY="python3 -m carto.distribution.cli"
DATA="$(mktemp -d -t carto-dist-cli-XXXXXX)"
trap 'rm -rf "$DATA"' EXIT

echo "== 数据根目录: $DATA =="

echo
echo "[1] 教务登记并下发各考场独立数据库"
$PY --root "$DATA" academy provision \
  --manifest examples/distribution-manifest.json --secret local-demo-secret

echo
echo "[2] R1 正常发卷，并用同一调用方编号重放取回原结果"
$PY --root "$DATA" room issue --room R1 --caller-ref CALL-1 \
  --student-id S-001 --issue-no PRINT-2026-A --roll-no P-A-001
$PY --root "$DATA" room issue --room R1 --caller-ref CALL-1 \
  --student-id S-001 --issue-no PRINT-2026-A --roll-no P-A-001

echo
echo "[3] 同编号不同内容被拒绝（预期 exit code 2）"
set +e
$PY --root "$DATA" room issue --room R1 --caller-ref CALL-1 \
  --student-id S-002 --issue-no PRINT-2026-A --roll-no P-A-002
rc=$?
set -e
[ "$rc" -eq 2 ] && echo "   已按预期拒绝 (exit=$rc)"

echo
echo "[4] R2 把未领卷的 S-003 换场到 R3（生成签名交接文件）"
TRANSFER="$($PY --root "$DATA" room transfer --room R2 --caller-ref CALL-2 \
  --student-id S-003 --to-room R3)"
echo "$TRANSFER"
HANDOFF="$(echo "$TRANSFER" | python3 -c 'import json,sys; print(json.load(sys.stdin)["file_path"])')"

echo
echo "[5] R3 接收交接，并用本考场库存 P-B-003 发卷"
$PY --root "$DATA" room receive --room R3 --caller-ref CALL-3 --envelope "$HANDOFF"
$PY --root "$DATA" room issue --room R3 --caller-ref CALL-4 \
  --student-id S-003 --issue-no PRINT-2026-B --roll-no P-B-003

echo
echo "[6] 各考场独立导出上交流水"
B3="$($PY --root "$DATA" room export --room R3 | python3 -c 'import json,sys; print(json.load(sys.stdin)["bundle_path"])')"
B2="$($PY --root "$DATA" room export --room R2 | python3 -c 'import json,sys; print(json.load(sys.stdin)["bundle_path"])')"
B1="$($PY --root "$DATA" room export --room R1 | python3 -c 'import json,sys; print(json.load(sys.stdin)["bundle_path"])')"

echo
echo "[7] 教务先收 R3（缺交接依据 -> 待核），再补 R2/R1（自动确认）"
$PY --root "$DATA" academy ingest --bundle "$B3"
$PY --root "$DATA" academy student --student-id S-003
$PY --root "$DATA" academy ingest --bundle "$B2"
$PY --root "$DATA" academy ingest --bundle "$B1"

echo
echo "[8] 按学生、按卷号核对，以及总览（S-005 从未发卷 -> 未收到发卷记录）"
$PY --root "$DATA" academy student --student-id S-003
$PY --root "$DATA" academy roll --roll-no P-B-003
$PY --root "$DATA" academy summary

echo
echo "CLI 复跑用例全部完成。"
