#!/usr/bin/env sh
# Idempotent launcher for Pant Web (BaiduPCS-Go relay shell, default port 8097).
# Works on Termux and standard Linux. Override install dir with PANT_WEB_DIR.
export PATH="${PATH:-/usr/local/bin:/usr/bin:/bin}"
APP_DIR="${PANT_WEB_DIR:-$HOME/baidu-pcs}"
PIDFILE="$APP_DIR/server.pid"
LOGDIR="$APP_DIR/log"
PORT="${BAIDU_PORT:-8097}"

export BAIDU_HOST="${BAIDU_HOST:-0.0.0.0}"
export BAIDU_PORT="$PORT"
export PYTHONUNBUFFERED="1"
export PYTHONIOENCODING="utf-8"
mkdir -p "$LOGDIR" "$APP_DIR/bin"

is_running() {
  PID="$1"
  [ -n "$PID" ] || return 1
  [ -d "/proc/$PID" ] || return 1
  COMM=""
  read COMM < "/proc/$PID/comm" 2>/dev/null || return 1
  case "$COMM" in
    python*) ;;
    *) return 1 ;;
  esac
  CWD="$(readlink "/proc/$PID/cwd" 2>/dev/null || true)"
  [ "$CWD" = "$APP_DIR" ] || return 1
  return 0
}

# Fast path: health endpoint answers -> service is up.
if curl -fsS -m 2 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
  if [ -f "$PIDFILE" ]; then
    PID="$(cat "$PIDFILE" 2>/dev/null || true)"
    if is_running "$PID"; then
      exit 0
    fi
  fi
  for D in /proc/[0-9]*; do
    PID="${D#/proc/}"
    COMM=""
    read COMM < "$D/comm" 2>/dev/null || continue
    case "$COMM" in
      python*)
        if is_running "$PID"; then
          echo "$PID" > "$PIDFILE"
          exit 0
        fi
        ;;
    esac
  done
  exit 0
fi

if [ -f "$PIDFILE" ]; then
  PID="$(cat "$PIDFILE" 2>/dev/null || true)"
  if is_running "$PID"; then
    exit 0
  fi
fi

rm -f "$PIDFILE" 2>/dev/null || true
cd "$APP_DIR" || exit 1
setsid nohup python3 -u "$APP_DIR/server.py" >> "$LOGDIR/server.log" 2>&1 < /dev/null &
NEW_PID=$!
echo "$NEW_PID" > "$PIDFILE"

i=0
while [ "$i" -lt 15 ]; do
  if curl -fsS -m 2 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
    exit 0
  fi
  sleep 1
  i=$((i + 1))
done

if is_running "$NEW_PID"; then
  echo "pant-web running pid $NEW_PID but health check failed" >&2
else
  echo "pant-web failed to start, see $LOGDIR/server.log" >&2
  rm -f "$PIDFILE" 2>/dev/null || true
fi
exit 1
