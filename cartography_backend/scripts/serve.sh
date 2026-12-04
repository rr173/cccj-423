#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PYTHONPATH="$ROOT" python3 -m carto.cli serve --root "${CARTO_DATA:-./cartodata}" --host "${CARTO_HOST:-127.0.0.1}" --port "${CARTO_PORT:-8000}" "$@"
