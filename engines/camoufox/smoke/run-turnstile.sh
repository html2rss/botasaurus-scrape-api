#!/usr/bin/env bash
# Opt-in smoke (needs internet): the sidecar solves Cloudflare's public test Turnstile
# widgets. The sidecar sits on an internal network only; the one route out is the
# recording proxy, which tunnels CONNECT to challenges.cloudflare.com alone.
set -euo pipefail

cd "$(dirname "$0")/../../.."
IMAGE="${IMAGE:-camoufox-sidecar:dev}"
SUFFIX="$$"
NET="camoufox-turnstile-$SUFFIX"
PROXY="camoufox-turnstile-proxy-$SUFFIX"
SIDECAR="camoufox-turnstile-sidecar-$SUFFIX"
SMOKE_DIR="$(pwd)/engines/camoufox/smoke"
PROXY_IMAGE="python:3.14-slim-bookworm@sha256:b295aff0442bf828c71e01c8e6f4eab2076635fd84acc31099132efda6baffb7"
SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(12))')"
PROXY_USER="smoke-user"

cleanup() {
  docker rm -f "$PROXY" "$SIDECAR" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
}
trap cleanup EXIT

if [ "${SMOKE_SKIP_BUILD:-0}" != "1" ]; then
  docker build -f engines/camoufox/Dockerfile -t "$IMAGE" .
fi

docker network create --internal "$NET" >/dev/null
docker run -d --name "$SIDECAR" --network "$NET" --init --shm-size=1g \
  --read-only --cap-drop ALL --security-opt no-new-privileges:true \
  --tmpfs /tmp:size=256m,uid=1000,gid=1000,mode=1777 \
  -v "$SMOKE_DIR":/smoke:ro "$IMAGE" >/dev/null

# Created on the default bridge (egress), then joined to the internal network.
docker create --name "$PROXY" -e PORT=8001 -e CONTROL_HOSTPORT=none \
  -e "PROXY_CREDENTIAL=$PROXY_USER:$SECRET" -e TUNNEL_ALLOW=challenges.cloudflare.com \
  -v "$SMOKE_DIR":/smoke:ro "$PROXY_IMAGE" python -u /smoke/recording_proxy.py >/dev/null
docker network connect "$NET" "$PROXY"
docker start "$PROXY" >/dev/null

for _ in $(seq 1 60); do
  docker exec "$SIDECAR" python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2)" 2>/dev/null && break
  sleep 2
done

rc=0
docker exec "$SIDECAR" python /smoke/turnstile_client.py "http://$PROXY_USER:$SECRET@$PROXY:8001" || rc=$?
echo "--- proxy log (what left the sidecar)"
docker logs "$PROXY" 2>&1 | sed "s/$SECRET/[redacted]/g"
[ "$rc" = 0 ] && echo "turnstile smoke passed" || echo "turnstile smoke FAILED"
exit "$rc"
