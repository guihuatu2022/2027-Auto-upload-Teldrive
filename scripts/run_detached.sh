#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_ROOT"

mkdir -p run logs state

PYTHON_BIN="${PYTHON_BIN:-}"
if [[ -z "$PYTHON_BIN" ]]; then
  if [[ -x "$PROJECT_ROOT/.venv/bin/python3" ]]; then
    PYTHON_BIN="$PROJECT_ROOT/.venv/bin/python3"
  else
    PYTHON_BIN="$(command -v python3)"
  fi
fi

PID_FILE="$PROJECT_ROOT/run/sync.pid"
LOCK_FILE="$PROJECT_ROOT/run/sync.lock"
STATUS_FILE="$PROJECT_ROOT/run/status.json"
QUOTA_FILE="$PROJECT_ROOT/state/daily_quota.json"

ACTION="${1:-start}"
shift || true

is_lock_held() {
  if command -v flock >/dev/null 2>&1 && [[ -f "$LOCK_FILE" ]]; then
    if flock -n "$LOCK_FILE" true 2>/dev/null; then
      return 1
    else
      return 0
    fi
  fi
  if [[ -f "$PID_FILE" ]]; then
    local pid
    pid="$(cat "$PID_FILE" 2>/dev/null || true)"
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      return 0
    fi
  fi
  return 1
}

read_today_quota_status() {
  "$PYTHON_BIN" - "$QUOTA_FILE" <<'PYEOF'
import json, sys
from datetime import datetime
from zoneinfo import ZoneInfo

path = sys.argv[1]
today = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
try:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    day = (data.get("days") or {}).get(today) or {}
    print(day.get("status") or "idle")
except Exception:
    print("idle")
PYEOF
}

case "$ACTION" in
  start)
    FORCE_FLAG=""
    for arg in "$@"; do
      if [[ "$arg" == "--force" ]]; then
        FORCE_FLAG="--force"
      fi
    done

    if is_lock_held; then
      RUNNING_PID="$(cat "$PID_FILE" 2>/dev/null || echo 'unknown')"
      echo "STATE=running"
      echo "[防重入] 检测到已有同步任务在后台运行 (PID=${RUNNING_PID})，不中断、不重复拉起。"
      exit 0
    fi

    if [[ -z "$FORCE_FLAG" ]]; then
      TODAY_STATUS="$(read_today_quota_status)"
      if [[ "$TODAY_STATUS" == "completed" || "$TODAY_STATUS" == "quota_reached" || "$TODAY_STATUS" == "circuit_broken" ]]; then
        echo "STATE=${TODAY_STATUS}"
        echo "[防重复] 北京时间今日任务状态已为 ${TODAY_STATUS}，跳过重复拉起（如需强行续跑请使用 --force）。"
        exit 0
      fi
    fi

    TODAY_CST="$(TZ=Asia/Shanghai date +%F)"
    NOHUP_LOG="$PROJECT_ROOT/logs/detached_${TODAY_CST}.log"

    setsid nohup "$PYTHON_BIN" "$PROJECT_ROOT/main.py" "$@" >> "$NOHUP_LOG" 2>&1 < /dev/null &
    CHILD_PID=$!
    echo "$CHILD_PID" > "$PID_FILE"
    sleep 2

    if kill -0 "$CHILD_PID" 2>/dev/null; then
      echo "STATE=running"
      echo "[已脱离会话启动] PID=${CHILD_PID}，日志输出至 ${NOHUP_LOG}"
    else
      echo "STATE=finished_early"
      echo "[启动后快速结束] 请查看状态或日志 ${NOHUP_LOG}"
    fi
    ;;

  status)
    TODAY_CST="$(TZ=Asia/Shanghai date +%F)"
    SYNC_LOG="$PROJECT_ROOT/logs/sync_${TODAY_CST}.log"
    if is_lock_held; then
      RUNNING_PID="$(cat "$PID_FILE" 2>/dev/null || echo 'unknown')"
      echo "STATE=running"
      echo "PID=${RUNNING_PID}"
      if [[ -f "$STATUS_FILE" ]]; then
        cat "$STATUS_FILE"
      fi
      if [[ -f "$SYNC_LOG" ]]; then
        echo ""
        echo "=== 今日最新日志 (最后 25 行) ==="
        tail -n 25 "$SYNC_LOG"
      fi
      exit 0
    fi

    TODAY_STATUS="$(read_today_quota_status)"
    echo "STATE=${TODAY_STATUS}"
    if [[ -f "$STATUS_FILE" ]]; then
      cat "$STATUS_FILE"
    fi
    if [[ -f "$SYNC_LOG" ]]; then
      echo ""
      echo "=== 今日最新日志 (最后 30 行) ==="
      tail -n 30 "$SYNC_LOG"
    fi
    ;;

  dry-run)
    exec "$PYTHON_BIN" "$PROJECT_ROOT/main.py" --dry-run "$@"
    ;;

  test-mail)
    exec "$PYTHON_BIN" "$PROJECT_ROOT/main.py" --test-mail "$@"
    ;;

  probe-api)
    exec "$PYTHON_BIN" "$PROJECT_ROOT/main.py" --probe-api "$@"
    ;;

  *)
    echo "用法: $0 {start [--force]|status|dry-run|test-mail|probe-api}"
    exit 2
    ;;
esac
