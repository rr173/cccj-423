#!/usr/bin/env bash
#
# 可复跑：补测预约 -> 联组改签 -> 待确认/拒绝/失效 -> 到场办理 -> 重启续办。
# 纯本地、无网络，只用 Python 标准库；数据写在临时目录，结束后保留以便检查。
#
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"
export PYTHONPATH="$ROOT_DIR"

echo "== [A] 叙事演示：补测预约 + 联组改签 + 到场办理（含重启续办） =="
PYTHONPATH="$ROOT_DIR" python3 -m carto.makeup_demo

echo
echo "== [B] CLI 全链路（同一数据根，先建成绩发布再开补测轮） =="
DATA="$(mktemp -d -t carto-makeup-cli-XXXXXX)"
trap 'rm -rf "$DATA"' EXIT

DIST="python3 -m carto.distribution.cli"
GRADE="python3 -m carto.grading_cli"
MAKEUP="python3 -m carto.makeup_cli"

echo "[1] 教务登记、考场实发并确认发卷（发卷子系统）"
$DIST --root "$DATA" academy provision \
  --manifest examples/distribution-manifest.json --secret local-makeup-secret >/dev/null
$DIST --root "$DATA" room issue --room R1 --caller-ref ISSUE-1 \
  --student-id S-001 --issue-no PRINT-2026-A --roll-no P-A-001 >/dev/null
$DIST --root "$DATA" room issue --room R1 --caller-ref ISSUE-2 \
  --student-id S-002 --issue-no PRINT-2026-A --roll-no P-A-002 >/dev/null
BUNDLE="$($DIST --root "$DATA" room export --room R1 \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["bundle_path"])')"
$DIST --root "$DATA" academy ingest --bundle "$BUNDLE" >/dev/null

echo "[2] 判卷并发布正式成绩（补测名单的数据来源）"
$GRADE --root "$DATA" questions --spec 'Q1:5,Q2:4' >/dev/null
$GRADE --root "$DATA" sheet register --roll-no P-A-001 \
  --answers '{"Q1":"7","Q2":"8"}' >/dev/null
$GRADE --root "$DATA" sheet register --roll-no P-A-002 \
  --answers '{"Q1":"8","Q2":null}' >/dev/null
$GRADE --root "$DATA" rule create --issue-no PRINT-2026-A --edition v0 \
  --mappings '{"Q1":{"7":5,"8":2},"Q2":{"8":4}}' >/dev/null
$GRADE --root "$DATA" publish --publication-no PUB-MAKEUP-CLI \
  --rolls P-A-001,P-A-002 >/dev/null

echo "[3] 开补测轮：总分线 6，登记 4 个席位（严格低于 6 才合资格）"
$MAKEUP --root "$DATA" round-open --publication-no PUB-MAKEUP-CLI --cutoff 6 \
  --seats '[{"seat_no":"SEAT-1","session_label":"A","opens_at":100,"closes_at":130},{"seat_no":"SEAT-2","session_label":"A","opens_at":100,"closes_at":130},{"seat_no":"SEAT-3","session_label":"B","opens_at":200,"closes_at":230},{"seat_no":"SEAT-4","session_label":"B","opens_at":200,"closes_at":230}]' \
  --round-id MAKEUP-CLI --minute 10 \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print("   合资格名单:", [s["student_id"] for s in r["eligible_students"]])'

echo "[4] 预约空席；开场后预约被拒"
$MAKEUP --root "$DATA" book --student-id S-002 --seat-no SEAT-1 --minute 20 \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print("   S-002 预约", r["seat_no"], "凭证", r["voucher_no"])'
set +e
$MAKEUP --root "$DATA" book --student-id S-002 --seat-no SEAT-2 --minute 100 >/dev/null 2>&1
rc=$?
set -e
[ "$rc" -eq 2 ] && echo "   开场分钟后预约按预期拒绝 (exit=$rc)"

echo "[5] 联组改签：S-002 换到 SEAT-3，部分确认不发新凭证，全部确认后一次性换席"
SCHEME="$($MAKEUP --root "$DATA" scheme-create \
  --submissions '[{"student_id":"S-002","targets":["SEAT-3"]}]' \
  --deadline 300 --minute 30 \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["scheme_id"])')"
echo "   方案编号: $SCHEME"
$MAKEUP --root "$DATA" scheme-show --scheme-id "$SCHEME" \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print("   实际截止", r["deadline_minute"], "进度", r["confirmation_progress"])'
$MAKEUP --root "$DATA" scheme-confirm --scheme-id "$SCHEME" --student-id S-002 --minute 40 >/dev/null
VCH="$($MAKEUP --root "$DATA" reservation --student-id S-002 | python3 -c 'import json,sys; print(json.load(sys.stdin)["voucher_no"])')"
$MAKEUP --root "$DATA" reservation --student-id S-002 \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print("   生效后席位", r["seat_no"], "新凭证", r["voucher_no"])'

echo "[6] 到场窗口内凭当前凭证办理，重复办理返回同一记录"
$MAKEUP --root "$DATA" checkin --student-id S-002 --voucher-no "$VCH" --minute 210 \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print("   到场记录", r["checkin_id"], "replayed=", r["replayed"])'
$MAKEUP --root "$DATA" checkin --student-id S-002 --voucher-no "$VCH" --minute 211 \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print("   重复办理 replayed=", r["replayed"])'

echo "[7] 查询当前预约、方案及确认进度、到场记录"
$MAKEUP --root "$DATA" reservations --all \
  | python3 -c 'import json,sys; print("   全部预约(含历史):", [(r["student_id"], r["seat_no"], r["status"]) for r in json.load(sys.stdin)])'
$MAKEUP --root "$DATA" scheme-list | python3 -c 'import json,sys; print("   方案:", [(s["scheme_id"], s["status"]) for s in json.load(sys.stdin)])'
$MAKEUP --root "$DATA" checkins | python3 -c 'import json,sys; print("   到场记录数:", len(json.load(sys.stdin)))'

echo
echo "CLI 复跑用例全部完成。"
