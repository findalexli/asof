#!/usr/bin/env bash
# Serve the API to the internet from this machine through a Cloudflare tunnel, with no open ports.
#
#   mkdir -p run && openssl rand -hex 16 > run/api_key
#   scripts/serve-public.sh start | stop | status
#
# Without further setup you get a temporary trycloudflare.com address, written to run/public_url. For a fixed
# one, on a domain you have on Cloudflare:
#
#   cloudflared tunnel login && cloudflared tunnel create asof && cloudflared tunnel route dns asof api.example.com
#
# and set ASOF_TUNNEL=asof and ASOF_PUBLIC_HOST=api.example.com. The server and the tunnel are restarted if
# they exit, and the server also if it stops answering searches.
set -u
cd "$(dirname "$0")/.."
RUN=${ASOF_RUN_DIR:-run} PORT=${ASOF_PORT:-8092}
KEY_FILE=${ASOF_KEY_FILE:-$RUN/api_key}
LOCAL=http://127.0.0.1:$PORT

server() {
  export ASOF_ALLOW_ANONYMOUS=false ASOF_API_KEYS="[\"$(cat "$KEY_FILE")\"]"
  while true; do
    .venv/bin/asof serve --port "$PORT" & echo $! >"$RUN/server.pid"
    wait $!
    echo "$(date -Is) server exited, restarting"
    sleep 5
  done
}

tunnel() {
  while true; do
    if [ -n "${ASOF_TUNNEL:-}" ]; then
      echo "https://$ASOF_PUBLIC_HOST" >"$RUN/public_url"
      cloudflared tunnel --no-autoupdate run --url "$LOCAL" "$ASOF_TUNNEL"
    else
      cloudflared tunnel --no-autoupdate --url "$LOCAL" 2>&1 | while read -r line; do
        echo "$line"
        grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' <<<"$line" >"$RUN/url.new" && mv "$RUN/url.new" "$RUN/public_url"
      done
    fi
    echo "$(date -Is) tunnel exited, restarting"
    sleep 5
  done
}

watchdog() {
  local failed=0
  local search='{"query":"weather","snapshot_as_of":"2024-01-01T00:00:00Z","mode":"index"}'
  while sleep 300; do
    if curl -sf -m 120 -o /dev/null -H "authorization: Bearer $(cat "$KEY_FILE")" \
      -H 'content-type: application/json' -d "$search" "$LOCAL/v1/search"; then
      failed=0
    elif [ $((failed += 1)) -ge 2 ]; then
      echo "$(date -Is) two searches failed, restarting the server"
      kill -USR1 "$(cat "$RUN/server.pid")"; sleep 3 # log where every thread is stuck
      kill "$(cat "$RUN/server.pid")"
      failed=0
    fi
  done
}

running() { kill -0 "$(cat "$RUN/$1.loop" 2>/dev/null)" 2>/dev/null; }

case "${1:-status}" in
server | tunnel | watchdog) "$1" ;;
start)
  [ -s "$KEY_FILE" ] || { echo "no API key in $KEY_FILE"; exit 1; }
  for job in server tunnel watchdog; do
    running $job || { setsid "$0" $job >>"$RUN/$job.log" 2>&1 </dev/null & echo $! >"$RUN/$job.loop"; }
  done ;;
stop) for job in watchdog tunnel server; do running $job && kill -- "-$(cat "$RUN/$job.loop")"; done ;;
status)
  for job in server tunnel watchdog; do running $job && echo "$job: running" || echo "$job: stopped"; done
  curl -sf -m 5 "$LOCAL/healthz" >/dev/null && echo "answering on $LOCAL"
  cat "$RUN/public_url" 2>/dev/null ;;
*) sed -n '2,5p' "$0"; exit 2 ;;
esac
