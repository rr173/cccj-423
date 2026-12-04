#!/usr/bin/env bash
# 启动判卷/成绩发布后台（同一数据根，含模拟纸卷发卷端点）。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT"
exec python3 -m carto.grading_server --root "${1:-./distdata}" \
  --host "${2:-127.0.0.1}" --port "${3:-8010}"
