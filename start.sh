#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${GP_PORT:-8765}"
HOST="127.0.0.1"
VENV_PY="$BASE_DIR/.venv/bin/python"
SERVER_LOG="$BASE_DIR/server.log"
CF_LOG="$BASE_DIR/cloudflared.log"

if [ ! -x "$VENV_PY" ]; then
  echo "[start.sh] Venv tidak ditemukan di $VENV_PY. Jalankan setup uv dulu." >&2
  exit 1
fi

if ! command -v cloudflared >/dev/null 2>&1; then
  echo "[start.sh] cloudflared tidak ditemukan. Pasang binary ARM64 ke /usr/local/bin/cloudflared." >&2
  exit 1
fi

if [ ! -f "$BASE_DIR/gp_daemon.dex" ]; then
  echo "[start.sh] gp_daemon.dex belum ada di $BASE_DIR" >&2
  exit 1
fi

GP_PIN="${GP_PIN:-$("$VENV_PY" -c 'import secrets, string; a = string.ascii_uppercase + string.digits; print("".join(secrets.choice(a) for _ in range(6)))')}"
GP_PROFILE="${GP_PROFILE:-silver-palace}"
export GP_PIN GP_PROFILE GP_HOST="$HOST" GP_PORT="$PORT"
[ -n "${GP_MAPPING:-}" ] && export GP_MAPPING

if [ -z "${GP_MAPPING:-}" ] && [ ! -f "$BASE_DIR/profiles/$GP_PROFILE/mapping.json" ]; then
  echo "[start.sh] Profil '$GP_PROFILE' tidak ditemukan di $BASE_DIR/profiles/" >&2
  echo "[start.sh] Profil tersedia:" >&2
  for d in "$BASE_DIR/profiles"/*/; do
    [ -f "${d}mapping.json" ] && echo "  - $(basename "$d")" >&2
  done
  exit 1
fi

SERVER_PID=""
CF_PID=""

cleanup() {
  local code=$?
  echo ""
  echo "[start.sh] Menghentikan server & cloudflared..."
  [ -n "$CF_PID" ] && kill "$CF_PID" 2>/dev/null || true
  [ -n "$SERVER_PID" ] && kill "$SERVER_PID" 2>/dev/null || true
  wait "$CF_PID" 2>/dev/null || true
  wait "$SERVER_PID" 2>/dev/null || true
  exit "$code"
}
trap cleanup EXIT INT TERM

: > "$SERVER_LOG"
: > "$CF_LOG"

"$VENV_PY" -u "$BASE_DIR/server.py" >"$SERVER_LOG" 2>&1 &
SERVER_PID=$!

READY=0
for _ in $(seq 1 40); do
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then
    echo "[start.sh] server.py gagal start:" >&2
    cat "$SERVER_LOG" >&2
    exit 1
  fi
  if curl -fsS "http://$HOST:$PORT/healthz" >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 0.25
done

if [ "$READY" -ne 1 ]; then
  echo "[start.sh] Timeout menunggu server lokal di http://$HOST:$PORT" >&2
  cat "$SERVER_LOG" >&2
  exit 1
fi

cloudflared tunnel --no-autoupdate --url "http://$HOST:$PORT" >"$CF_LOG" 2>&1 &
CF_PID=$!

TUNNEL_URL=""
for _ in $(seq 1 60); do
  if ! kill -0 "$CF_PID" 2>/dev/null; then
    echo "[start.sh] cloudflared gagal start:" >&2
    cat "$CF_LOG" >&2
    exit 1
  fi
  TUNNEL_URL="$(grep -oE 'https://[a-zA-Z0-9-]+\.trycloudflare\.com' "$CF_LOG" | head -n 1 || true)"
  if [ -n "$TUNNEL_URL" ]; then
    break
  fi
  sleep 0.5
done

echo "========================================================"
cat "$SERVER_LOG"
echo "--------------------------------------------------------"
echo "Profile    : ${GP_PROFILE}${GP_MAPPING:+ (override: $GP_MAPPING)}"
echo "PIN        : $GP_PIN"
echo "Local URL  : http://$HOST:$PORT/?token=$GP_PIN"
if [ -n "$TUNNEL_URL" ]; then
  echo "HTTPS URL  : ${TUNNEL_URL}/?token=${GP_PIN}"
else
  echo "HTTPS URL  : (belum terdeteksi, cek $CF_LOG)"
fi
echo "========================================================"
echo "Tekan Ctrl+C untuk berhenti."

wait -n "$SERVER_PID" "$CF_PID"
