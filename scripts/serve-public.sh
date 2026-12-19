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
CLOUDFLARED=${CLOUDFLARED:-$(command -v cloudflared || echo "$HOME/.local/bin/cloudflared")}
[ -s "$KEY_FILE" ] || { [ "${1:-}" != start ] || { echo "no API key in $KEY_FILE"; exit 1; }; }
mkdir -p "$LOGS"

server_loop() {
  export ASOF_ALLOW_ANONYMOUS=false ASOF_API_KEYS="[\"$(cat "$KEY_FILE")\"]"
  cd "$REPO"
  while true; do
    .venv/bin/python -m asof.cli serve --host 127.0.0.1 --port "$PORT" --no-indexer >>"$LOGS/serve-prod.log" 2>&1
    echo "$(date -Is) server exited ($?), restarting" >>"$LOGS/serve-prod.log"; sleep 5
  done
}

tunnel_loop() {
  while true; do
    "$CLOUDFLARED" tunnel --no-autoupdate --url "http://127.0.0.1:$PORT" >>"$LOGS/tunnel.log" 2>&1 &
    local cf=$!
    for _ in $(seq 60); do
      u=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOGS/tunnel.log" | tail -1)
      [ -n "$u" ] && { echo "$u" >"$RUN/public_url"; break; }; sleep 1
    done
    wait $cf; echo "$(date -Is) cloudflared exited, restarting" >>"$LOGS/tunnel.log"; sleep 5
  done
}

alive() { [ -s "$RUN/$1.pid" ] && kill -0 "$(cat "$RUN/$1.pid")" 2>/dev/null; }

case "${1:-status}" in
  start)
    if alive serve-loop; then echo "server: already running"; else
      setsid bash -c "$(declare -f server_loop); RUN=$RUN LOGS=$LOGS KEY_FILE=$KEY_FILE PORT=$PORT REPO=$REPO server_loop" \
        </dev/null >/dev/null 2>&1 & echo $! >"$RUN/serve-loop.pid"; echo "server: started"; fi
    if alive tunnel-loop; then echo "tunnel: already running"; else
      : >"$LOGS/tunnel.log"; rm -f "$RUN/public_url"
      setsid bash -c "$(declare -f tunnel_loop); RUN=$RUN LOGS=$LOGS PORT=$PORT CLOUDFLARED=$CLOUDFLARED tunnel_loop" \
        </dev/null >/dev/null 2>&1 & echo $! >"$RUN/tunnel-loop.pid"; echo "tunnel: started"; fi ;;
  stop)
    for p in serve-loop tunnel-loop; do
      alive $p && kill -- -"$(cat "$RUN/$p.pid")" 2>/dev/null && echo "$p: stopped"; rm -f "$RUN/$p.pid"; done ;;
  status)
    for p in serve-loop tunnel-loop; do alive $p && echo "$p: running" || echo "$p: stopped"; done
    curl -s -o /dev/null -w "local healthz: %{http_code}\n" "http://127.0.0.1:$PORT/healthz"
    [ -s "$RUN/public_url" ] && echo "public url: $(cat "$RUN/public_url")" ;;
  *) echo "usage: $0 start|stop|status"; exit 2 ;;
esac
