#!/usr/bin/env bash
# Serve the API publicly from one machine: the API on 127.0.0.1:$ASOF_PORT, exposed through a Cloudflare quick
# tunnel (no account, no open ports; https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/).
# Both run in restart loops. The tunnel's public URL (it changes whenever the tunnel restarts) is written to
# $ASOF_RUN_DIR/public_url. Store paths and other settings come from .env; anonymous access is always off and the
# accepted API key is read from $ASOF_KEY_FILE (create one: mkdir -p run && openssl rand -hex 16 > run/api_key).
# ASOF_RUN_DIR, ASOF_KEY_FILE and ASOF_PORT may be set in the environment or in .env.
#
#   scripts/serve-public.sh start    # start whichever of server/tunnel is not running
#   scripts/serve-public.sh stop     # stop both
#   scripts/serve-public.sh status
set -u
REPO=$(cd "$(dirname "$0")/.." && pwd)
envval() { [ -f "$REPO/.env" ] && sed -n "s/^$1=//p" "$REPO/.env" | tail -1; }  # .env is not shell: read, don't source
RUN=${ASOF_RUN_DIR:-$(envval ASOF_RUN_DIR)}; RUN=${RUN:-$REPO/run}
LOGS=$RUN/logs
KEY_FILE=${ASOF_KEY_FILE:-$(envval ASOF_KEY_FILE)}; KEY_FILE=${KEY_FILE:-$RUN/api_key}
PORT=${ASOF_PORT:-$(envval ASOF_PORT)}; PORT=${PORT:-8092}
# Optional named tunnel (stable hostname; needs `cloudflared tunnel login/create/route dns` once). Unset = quick tunnel.
TUNNEL=${ASOF_TUNNEL:-$(envval ASOF_TUNNEL)}; HOST=${ASOF_PUBLIC_HOST:-$(envval ASOF_PUBLIC_HOST)}
CLOUDFLARED=${CLOUDFLARED:-$(command -v cloudflared || echo "$HOME/.local/bin/cloudflared")}
[ -s "$KEY_FILE" ] || { [ "${1:-}" != start ] || { echo "no API key in $KEY_FILE"; exit 1; }; }
mkdir -p "$LOGS"

server_loop() {
  export ASOF_ALLOW_ANONYMOUS=false ASOF_API_KEYS="[\"$(cat "$KEY_FILE")\"]"
  cd "$REPO"
  while true; do
    .venv/bin/python -m asof.cli serve --host 127.0.0.1 --port "$PORT" --no-indexer >>"$LOGS/serve-prod.log" 2>&1 &
    echo $! >"$RUN/server.pid"; wait $!
    echo "$(date -Is) server exited ($?), restarting" >>"$LOGS/serve-prod.log"; sleep 5
  done
}

tunnel_loop() {
  while true; do
    if [ -n "$TUNNEL" ]; then
      "$CLOUDFLARED" tunnel --no-autoupdate run --url "http://127.0.0.1:$PORT" "$TUNNEL" >>"$LOGS/tunnel.log" 2>&1 &
      echo "https://$HOST" >"$RUN/public_url"
    else
      "$CLOUDFLARED" tunnel --no-autoupdate --url "http://127.0.0.1:$PORT" >>"$LOGS/tunnel.log" 2>&1 &
    fi
    local cf=$!; echo $cf >"$RUN/cloudflared.pid"
    [ -n "$TUNNEL" ] || for _ in $(seq 60); do
      u=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOGS/tunnel.log" | tail -1)
      [ -n "$u" ] && { echo "$u" >"$RUN/public_url"; break; }; sleep 1
    done
    wait $cf; echo "$(date -Is) cloudflared exited, restarting" >>"$LOGS/tunnel.log"; sleep 5
  done
}

# A server can be up (healthz answers) while searches hang, so probe with a real search. After 2 failed probes in a
# row, dump every thread's stack into serve-prod.log (SIGUSR1) and kill the server; server_loop restarts it.
# Also probes the public URL, since an expired quick tunnel leaves cloudflared running but unreachable.
watch_loop() {
  local fails=0 body='{"query":"weather","snapshot_as_of":"2024-01-01T00:00:00Z","mode":"index","max_results":1}'
  sleep 300
  while true; do
    if curl -sf -m 180 -o /dev/null -H "authorization: Bearer $(cat "$KEY_FILE")" -H 'content-type: application/json' \
      -d "$body" "http://127.0.0.1:$PORT/v1/search"; then fails=0; else fails=$((fails + 1)); fi
    if [ "$fails" -ge 2 ] && [ -s "$RUN/server.pid" ]; then
      pid=$(cat "$RUN/server.pid")
      echo "$(date -Is) watchdog: search probe failed twice, dumping stacks and restarting $pid" >>"$LOGS/serve-prod.log"
      kill -USR1 "$pid" 2>/dev/null; sleep 3; kill "$pid" 2>/dev/null; fails=0; sleep 120
    fi
    # A quick tunnel can expire on Cloudflare's side while cloudflared keeps retrying; restart it (new URL unless named).
    if [ "$fails" -eq 0 ] && [ -s "$RUN/public_url" ] && [ -s "$RUN/cloudflared.pid" ]; then
      if curl -sf -m 30 -o /dev/null "$(cat "$RUN/public_url")/healthz"; then tfails=0; else tfails=$((${tfails:-0} + 1)); fi
      if [ "${tfails:-0}" -ge 2 ]; then
        echo "$(date -Is) watchdog: public URL unreachable twice, restarting cloudflared" >>"$LOGS/tunnel.log"
        kill "$(cat "$RUN/cloudflared.pid")" 2>/dev/null; tfails=0; sleep 60
      fi
    fi
    sleep 300
  done
}

alive() { [ -s "$RUN/$1.pid" ] && kill -0 "$(cat "$RUN/$1.pid")" 2>/dev/null; }

case "${1:-status}" in
  start)
    if alive serve-loop; then echo "server: already running"; else
      setsid bash -c "$(declare -f server_loop); RUN=$RUN LOGS=$LOGS KEY_FILE=$KEY_FILE PORT=$PORT REPO=$REPO server_loop" \
        </dev/null >/dev/null 2>&1 & echo $! >"$RUN/serve-loop.pid"; echo "server: started"; fi
    if alive watch-loop; then echo "watchdog: already running"; else
      setsid bash -c "$(declare -f watch_loop); RUN=$RUN LOGS=$LOGS KEY_FILE=$KEY_FILE PORT=$PORT watch_loop" \
        </dev/null >/dev/null 2>&1 & echo $! >"$RUN/watch-loop.pid"; echo "watchdog: started"; fi
    if alive tunnel-loop; then echo "tunnel: already running"; else
      : >"$LOGS/tunnel.log"; rm -f "$RUN/public_url"
      setsid bash -c "$(declare -f tunnel_loop); RUN=$RUN LOGS=$LOGS PORT=$PORT CLOUDFLARED=$CLOUDFLARED TUNNEL='$TUNNEL' HOST='$HOST' tunnel_loop" \
        </dev/null >/dev/null 2>&1 & echo $! >"$RUN/tunnel-loop.pid"; echo "tunnel: started"; fi ;;
  stop)
    for p in serve-loop watch-loop tunnel-loop; do
      alive $p && kill -- -"$(cat "$RUN/$p.pid")" 2>/dev/null && echo "$p: stopped"; rm -f "$RUN/$p.pid"; done ;;
  status)
    for p in serve-loop watch-loop tunnel-loop; do alive $p && echo "$p: running" || echo "$p: stopped"; done
    curl -s -o /dev/null -w "local healthz: %{http_code}\n" "http://127.0.0.1:$PORT/healthz"
    [ -s "$RUN/public_url" ] && echo "public url: $(cat "$RUN/public_url")" ;;
  *) echo "usage: $0 start|stop|status"; exit 2 ;;
esac
