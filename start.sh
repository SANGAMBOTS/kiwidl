#!/usr/bin/env bash
set -euo pipefail

export PYTHONUNBUFFERED=1
# Normalise once before uvicorn and the bot inherit the environment.
RUN_BOT="$(python - <<'PY'
import os
flag = os.getenv("RUN_BOT", "1").strip()
if len(flag) >= 2 and flag[0] == flag[-1] and flag[0] in ("'", '"'):
    flag = flag[1:-1].strip()
print(flag if flag in ("0", "1") else "invalid")
PY
)"
export RUN_BOT
echo "[start.sh] RUN_BOT=$RUN_BOT"

export TMP_DIR="${TMP_DIR:-/tmp/kiwiapi}"
export TEMP_DIR="${TEMP_DIR:-/tmp/kiwibot}"
export COOKIES_FILE="${COOKIES_FILE:-/app/cookies.txt}"
if [ -n "${COOKIES_CONTENT:-}" ]; then
  printf '%s\n' "$COOKIES_CONTENT" > /app/cookies.txt
elif [ -f /etc/secrets/cookies.txt ] && [ ! -f /app/cookies.txt ]; then
  cp /etc/secrets/cookies.txt /app/cookies.txt
fi
export INTERNAL_API_BASE="http://127.0.0.1:${PORT:-8000}"
mkdir -p "$TMP_DIR" "$TEMP_DIR"

# Start Rust Extractor microservice on 127.0.0.1:8001
echo "[start.sh] Starting rust-extractor on 127.0.0.1:8001..."
/usr/local/bin/rust-extractor &
RUST_PID=$!

# Start Go Instagram Extractor microservice on 127.0.0.1:8002
echo "[start.sh] Starting ig-extractor on 127.0.0.1:8002..."
/usr/local/bin/ig-extractor &
IG_PID=$!

# Start KiwiAPI (FastAPI + uvicorn)
echo "[start.sh] Starting KiwiAPI on 0.0.0.0:${PORT:-8000}..."
cd /app
uvicorn api.main:app --host 0.0.0.0 --port "${PORT:-8000}" --workers 1 &
API_PID=$!

# Wait for local API to be ready before starting Telegram bot
for i in $(seq 1 30); do
  if curl -fsS "http://127.0.0.1:${PORT:-8000}/health" >/dev/null 2>&1; then
    echo "[start.sh] KiwiAPI is up!"
    break
  fi
  sleep 1
done

# Start KiwiBot with auto-restart in background (set RUN_BOT=0 on API-only services)
BOT_PID=""
if [ "${RUN_BOT:-1}" = "1" ]; then
  (
    cd /app/bot
    while true; do
      echo "[start.sh] Starting KiwiBot..."
      python bot.py || true
      echo "[start.sh] KiwiBot exited, restarting in 3s..."
      sleep 3
    done
  ) &
  BOT_PID=$!
else
  echo "[start.sh] Skipping KiwiBot. Set RUN_BOT to 1 on the bot service to enable it."
fi

cleanup() {
  kill "$BOT_PID" "$API_PID" "$RUST_PID" "$IG_PID" 2>/dev/null || true
}
trap cleanup SIGTERM SIGINT

# Keep container tied to uvicorn (web process)
wait "$API_PID"
EXIT_CODE=$?
kill "$BOT_PID" 2>/dev/null || true
exit "$EXIT_CODE"
