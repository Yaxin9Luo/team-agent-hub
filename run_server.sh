#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${TEAM_HUB_PORT:-8000}"
HOST="${TEAM_HUB_HOST:-0.0.0.0}"
DATA_DIR="${TEAM_HUB_DATA_DIR:-$SCRIPT_DIR/data}"
PID_FILE="$SCRIPT_DIR/server.pid"
LOG_FILE="$SCRIPT_DIR/server.log"
ACTION="${1:-restart}"

# Keep a stable home symlink when deployed on niulai DolphinFS.
case "$SCRIPT_DIR" in
  /mnt/dolphinfs/*)
    mkdir -p "$HOME/yaxinluo"
    ln -sfn "$SCRIPT_DIR" "$HOME/yaxinluo/team-agent-hub"
    ;;
esac

pick_python() {
  local cand
  for cand in \
    "${TEAM_HUB_PYTHON:-}" \
    "$HOME/yaxinluo/reward-env/py/bin/python3.12" \
    "/mlp/conda/envs/jupyterlab/bin/python3" \
    "/mlp/conda/envs/codelab/bin/python3" \
    "$(command -v python3 2>/dev/null || true)"; do
    if [ -n "$cand" ] && [ -x "$cand" ]; then
      echo "$cand"
      return 0
    fi
  done
  return 1
}

stop_server() {
  if [ -f "$PID_FILE" ]; then
    local old_pid
    old_pid="$(cat "$PID_FILE" 2>/dev/null || true)"
    if [ -n "$old_pid" ] && kill -0 "$old_pid" 2>/dev/null; then
      kill "$old_pid" 2>/dev/null || true
      for _ in $(seq 1 20); do
        if ! kill -0 "$old_pid" 2>/dev/null; then
          break
        fi
        sleep 0.2
      done
      if kill -0 "$old_pid" 2>/dev/null; then
        kill -9 "$old_pid" 2>/dev/null || true
      fi
    fi
    rm -f "$PID_FILE"
  fi
}

status_server() {
  if [ -f "$PID_FILE" ]; then
    local pid
    pid="$(cat "$PID_FILE" 2>/dev/null || true)"
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      echo "Team Agent Hub is running (PID $pid) on port $PORT"
      return 0
    fi
  fi
  echo "Team Agent Hub is stopped"
  return 1
}

start_server() {
  if status_server >/dev/null 2>&1; then
    status_server
    return 0
  fi

  local py
  py="$(pick_python)" || {
    echo "No suitable python3 binary found." >&2
    exit 1
  }

  mkdir -p "$DATA_DIR"
  cd "$SCRIPT_DIR"
  nohup "$py" "$SCRIPT_DIR/hub/server.py" \
    --host "$HOST" \
    --port "$PORT" \
    --data-dir "$DATA_DIR" \
    --allow-remote \
    </dev/null >>"$LOG_FILE" 2>&1 &
  local new_pid=$!
  echo "$new_pid" > "$PID_FILE"

  for _ in $(seq 1 40); do
    if curl -sf --noproxy '*' "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
      local ip
      ip="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
      echo "Team Agent Hub running (PID $new_pid, python=$py): http://${ip:-127.0.0.1}:${PORT}/"
      return 0
    fi
    if ! kill -0 "$new_pid" 2>/dev/null; then
      echo "Team Agent Hub exited prematurely; tailing log:" >&2
      tail -n 30 "$LOG_FILE" >&2 || true
      exit 1
    fi
    sleep 0.5
  done

  echo "Team Agent Hub failed health check within 20s; tailing log:" >&2
  tail -n 30 "$LOG_FILE" >&2 || true
  exit 1
}

case "$ACTION" in
  start)
    start_server
    ;;
  stop)
    stop_server
    echo "Team Agent Hub stopped"
    ;;
  restart)
    stop_server
    start_server
    ;;
  status)
    status_server
    ;;
  *)
    echo "Usage: $0 {start|stop|restart|status}" >&2
    exit 2
    ;;
esac
