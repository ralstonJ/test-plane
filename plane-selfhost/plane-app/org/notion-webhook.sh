#!/usr/bin/env bash
# The Notion webhook's public address and its state (see notionhook.py). Run from plane-selfhost/.
#
#   plane-app/org/notion-webhook.sh start    start the tunnel, print the URL to give Notion, and wait an
#                                            hour for Notion's verification request
#   plane-app/org/notion-webhook.sh token    print the verification token Notion sent (to paste into Notion)
#   plane-app/org/notion-webhook.sh status   the tunnel, the linked databases and the last events
#   plane-app/org/notion-webhook.sh stop     stop the tunnel
#
# The tunnel is a Cloudflare quick tunnel (cloudflared, no account): https://<random>.trycloudflare.com
# reaches the proxy's port 8090 on this machine, which serves POST /notion/webhook and nothing else
# (Caddyfile). Its address is new each time the tunnel starts: give Notion the new one (and verify again).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
app="$(dirname "$here")"
state="$app/.notion-tunnel"                      # pid, url and log of the tunnel (git-ignored)
hook() { docker compose -f "$app/docker-compose.yaml" --env-file "$app/plane.env" exec -T org-api python -u /app/notionhook.py "$@"; }
running() { [ -f "$state/pid" ] && kill -0 "$(cat "$state/pid")" 2>/dev/null; }

case "${1:-}" in
  start)
    if running && [ -s "$state/url" ]; then
      echo "The tunnel is already running."
    else
      command -v cloudflared >/dev/null || { echo "cloudflared is not installed (macOS: brew install cloudflared)." >&2; exit 1; }
      code="$(curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:8090/ || true)"
      if [ "$code" != "404" ]; then
        echo "Nothing answers on 127.0.0.1:8090: recreate the proxy (docker compose ... up -d --no-deps --force-recreate proxy)." >&2
        exit 1
      fi
      mkdir -p "$state"
      rm -f "$state/url"
      nohup cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8090 >"$state/cloudflared.log" 2>&1 &
      echo $! >"$state/pid"
      for _ in $(seq 1 60); do
        url="$(grep -Eo 'https://[-a-z0-9]+\.trycloudflare\.com' "$state/cloudflared.log" | head -1 || true)"
        [ -n "$url" ] && break
        running || { echo "cloudflared stopped; its log is $state/cloudflared.log" >&2; exit 1; }
        sleep 1
      done
      [ -n "${url:-}" ] || { echo "cloudflared gave no address within a minute; its log is $state/cloudflared.log" >&2; exit 1; }
      echo "$url" >"$state/url"
    fi
    echo "Webhook URL for Notion: $(cat "$state/url")/notion/webhook"
    hook open
    ;;
  token)
    hook token
    ;;
  status)
    if running && [ -s "$state/url" ]; then
      echo "Tunnel: running, webhook URL $(cat "$state/url")/notion/webhook"
    else
      echo "Tunnel: not running (notion-webhook.sh start)"
    fi
    hook status
    ;;
  stop)
    if running; then kill "$(cat "$state/pid")"; echo "Tunnel stopped."; else echo "The tunnel was not running."; fi
    rm -f "$state/pid" "$state/url"
    ;;
  *)
    echo "usage: notion-webhook.sh start|token|status|stop" >&2
    exit 2
    ;;
esac
