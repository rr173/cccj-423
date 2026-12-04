#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PYTHONPATH="$ROOT" exec python3 -m carto.cli serve --root "${1:-./cartodata}" \
  --host "${2:-127.0.0.1}" --port "${3:-8000}"
