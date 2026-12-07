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

read_tz_name() {
  "$PYTHON_BIN" - "$PROJECT_ROOT/.env" <<'PYEOF'
import json, os, sys
from pathlib import Path

tz = os.environ.get("TZ_NAME", "").strip()
env_path = Path(sys.argv[1])
if not tz and env_path.is_file():
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        k, v = line.split("=", 1)
        if k.strip() == "TZ_NAME":
            v = v.strip()
            if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
                try:
                    p = json.loads(v)
                    v = p if isinstance(p, str) else v[1:-1]
                except Exception:
                    v = v[1:-1]
            elif len(v) >= 2 and v[0] == "'" and v[-1] == "'":
                v = v[1:-1]
            tz = v.strip()
            break
print(tz or "Asia/Shanghai")
PYEOF
}

TZ_NAME="$(read_tz_name)"

read_today_quota_status() {
  "$PYTHON_BIN" - "$QUOTA_FILE" "$TZ_NAME" <<'PYEOF'
import json, sys
from datetime import datetime
from zoneinfo import ZoneInfo

path, tz_name = sys.argv[1], sys.argv[2]
today = datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d")
try:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    day = (data.get("days") or {}).get(today) or {}
    print(day.get("status") or "idle")
except Exception:
    print("idle")
PYEOF
}

read_effective_status() {
  "$PYTHON_BIN" - "$QUOTA_FILE" "$STATUS_FILE" "$TZ_NAME" <<'PYEOF'
import json, sys
from datetime import datetime
from zoneinfo import ZoneInfo

quota_path, status_path, tz_name = sys.argv[1], sys.argv[2], sys.argv[3]
today = datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d")
terminal = {"completed", "quota_reached", "circuit_broken", "error"}

quota_status = "idle"
try:
    with open(quota_path, "r", encoding="utf-8") as f:
        qdata = json.load(f)
    day = (qdata.get("days") or {}).get(today) or {}
    quota_status = str(day.get("status") or "idle")
except Exception:
    quota_status = "idle"

if quota_status in terminal:
    print(quota_status)
    raise SystemExit(0)

# 跨午夜场景或异常退出：结合 run/status.json 判定真实终态
try:
    with open(status_path, "r", encoding="utf-8") as f:
        sdata = json.load(f)
    st = str(sdata.get("state") or "")
    ended_at = str(sdata.get("ended_at") or "")
    started_at = str(sdata.get("started_at") or "")
    if st == "running":
        print("error")
        raise SystemExit(0)
    if st in terminal and (ended_at.startswith(today) or started_at.startswith(today)):
        print(st)
        raise SystemExit(0)
except Exception:
    pass

print(quota_status)
PYEOF
}

resolve_latest_sync_log() {
  local today_cst="$1"
  local candidate="$PROJECT_ROOT/logs/sync_${today_cst}.log"
  if [[ -f "$candidate" ]]; then
    echo "$candidate"
    return 0
  fi
  local latest
  latest="$(ls -1t "$PROJECT_ROOT"/logs/sync_*.log 2>/dev/null | head -n 1 || true)"
  if [[ -n "$latest" ]]; then
    echo "$latest"
  fi
}

cleanup_old_detached_logs() {
  find "$PROJECT_ROOT/logs" -maxdepth 1 -type f \( -name 'detached_*.log' -o -name 'sync_*.log' -o -name 'dry_run_*.log' -o -name 'mail_preview_*.html' \) -mtime +14 -delete 2>/dev/null || true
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

    cleanup_old_detached_logs

    TODAY_CST="$(TZ="$TZ_NAME" date +%F)"
    NOHUP_LOG="$PROJECT_ROOT/logs/detached_${TODAY_CST}.log"

    setsid nohup "$PYTHON_BIN" "$PROJECT_ROOT/main.py" "$@" >> "$NOHUP_LOG" 2>&1 < /dev/null &
    CHILD_PID=$!
    echo "$CHILD_PID" > "$PID_FILE"
    sleep 2

    if kill -0 "$CHILD_PID" 2>/dev/null; then
      echo "STATE=running"
      echo "[已脱离会话启动] PID=${CHILD_PID}，日志输出至 ${NOHUP_LOG}"
    else
      EFFECTIVE_STATUS="$(read_effective_status)"
      if [[ "$EFFECTIVE_STATUS" == "completed" || "$EFFECTIVE_STATUS" == "quota_reached" ]]; then
        echo "STATE=${EFFECTIVE_STATUS}"
        echo "[启动后快速收工] 状态=${EFFECTIVE_STATUS}，日志输出至 ${NOHUP_LOG}"
      elif [[ "$EFFECTIVE_STATUS" == "circuit_broken" || "$EFFECTIVE_STATUS" == "error" ]]; then
        echo "STATE=${EFFECTIVE_STATUS}"
        echo "[启动后异常退出] 状态=${EFFECTIVE_STATUS}，请查看日志 ${NOHUP_LOG}"
        tail -n 30 "$NOHUP_LOG" 2>/dev/null || true
        exit 1
      else
        echo "STATE=finished_early"
        echo "[启动失败/早退] 进程在初始化完成前退出 (effective=${EFFECTIVE_STATUS})，日志 ${NOHUP_LOG} 最后 30 行："
        tail -n 30 "$NOHUP_LOG" 2>/dev/null || true
        exit 1
      fi
    fi
    ;;

  status)
    TODAY_CST="$(TZ="$TZ_NAME" date +%F)"
    SYNC_LOG="$(resolve_latest_sync_log "$TODAY_CST")"
    if is_lock_held; then
      RUNNING_PID="$(cat "$PID_FILE" 2>/dev/null || echo 'unknown')"
      echo "STATE=running"
      echo "PID=${RUNNING_PID}"
      if [[ -f "$STATUS_FILE" ]]; then
        cat "$STATUS_FILE"
      fi
      if [[ -n "$SYNC_LOG" && -f "$SYNC_LOG" ]]; then
        echo ""
        echo "=== 最新日志 ($(basename "$SYNC_LOG") 最后 25 行) ==="
        tail -n 25 "$SYNC_LOG"
      fi
      exit 0
    fi

    EFFECTIVE_STATUS="$(read_effective_status)"
    echo "STATE=${EFFECTIVE_STATUS}"
    if [[ -f "$STATUS_FILE" ]]; then
      cat "$STATUS_FILE"
    fi
    if [[ -n "$SYNC_LOG" && -f "$SYNC_LOG" ]]; then
      echo ""
      echo "=== 最新日志 ($(basename "$SYNC_LOG") 最后 30 行) ==="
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
