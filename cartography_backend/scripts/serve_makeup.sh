#!/usr/bin/env bash
# 启动补测预约/联组改签后台（同一数据根，复用判卷发布的成绩快照）。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT"
exec python3 -m carto.makeup_server --root "${1:-./distdata}" \
  --host "${2:-127.0.0.1}" --port "${3:-8020}"
