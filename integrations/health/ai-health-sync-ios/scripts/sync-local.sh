#!/bin/bash
# Local-only iPhone -> Mac sync. Does not create a listener or a launch agent.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CLI="${HEALTHSYNC_CLI:-$ROOT/macOS/HealthSyncCLI/.build/release/healthsync}"
PY="${HEALTHSYNC_PYTHON:-python3}"
export HEALTHSYNC_CLI="$CLI"
export PYTHONDONTWRITEBYTECODE=1
MODE="${1:-once}"
if [ "$#" -gt 0 ]; then shift; fi
if [ "$MODE" = "build" ]; then
  (cd "$ROOT/macOS/HealthSyncCLI" && swift build -c release)
  "$CLI" version
  exit 0
fi
if [ ! -x "$CLI" ]; then
  printf '%s\n' "请先执行: bash scripts/sync-local.sh build" >&2
  exit 1
fi
case "$MODE" in
  pair) exec "$CLI" scan "$@" ;;
  pair-wait) exec "$CLI" scan --wait "$@" ;;
  discover) exec "$CLI" discover "$@" ;;
  check) exec "$PY" "$ROOT/mcp-server/local_sync.py" --diagnose "$@" ;;
  once) exec "$PY" "$ROOT/mcp-server/local_sync.py" "$@" ;;
  watch) exec "$PY" "$ROOT/mcp-server/local_sync.py" --watch "$@" ;;
  *) printf '%s\n' "用法: sync-local.sh {build|pair|pair-wait|discover|check|once|watch} [options]" >&2; exit 2 ;;
esac
