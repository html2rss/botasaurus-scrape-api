#!/usr/bin/env bash
# Integration smoke: the sidecar image renders through a recording proxy on an internal
# network, and nothing reaches loopback or the control port directly.
set -euo pipefail

cd "$(dirname "$0")/../../.."
IMAGE="${IMAGE:-camoufox-sidecar:dev}"
SUFFIX="$$"
NET="camoufox-smoke-$SUFFIX"
PROXY="camoufox-smoke-proxy-$SUFFIX"
SIDECAR="camoufox-smoke-sidecar-$SUFFIX"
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

SIDECAR_IP="$(docker inspect -f "{{(index .NetworkSettings.Networks \"$NET\").IPAddress}}" "$SIDECAR")"
CTRL="$SIDECAR_IP:8080"

docker run -d --name "$PROXY" --network "$NET" -e PORT=8001 -e "CONTROL_HOSTPORT=$CTRL" \
  -e "PROXY_CREDENTIAL=$PROXY_USER:$SECRET" \
  -v "$SMOKE_DIR":/smoke:ro "$PROXY_IMAGE" python -u /smoke/recording_proxy.py >/dev/null

docker exec -d "$SIDECAR" python /smoke/loopback_server.py

for _ in $(seq 1 30); do
  docker exec "$SIDECAR" test -f /tmp/canary-ready && break
  sleep 1
done
docker exec "$SIDECAR" test -f /tmp/canary-ready || { echo "FAIL canary not ready"; exit 1; }
echo "canary listening on: $(docker exec "$SIDECAR" cat /tmp/canary-ready)"

for _ in $(seq 1 60); do
  if docker exec "$SIDECAR" python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2)" 2>/dev/null; then
    break
  fi
  sleep 2
done

docker exec "$SIDECAR" python /smoke/client.py "http://$PROXY_USER:$SECRET@$PROXY:8001" "http://$CTRL" "$SECRET"

proxy_log="$(docker logs "$PROXY" 2>&1)"
direct_log="$(docker exec "$SIDECAR" cat /tmp/direct-hits.log)"
sidecar_log="$(docker logs "$SIDECAR" 2>&1)"
fail=0
check() { if ! "$@"; then fail=1; fi; }

expect_in() { # description, haystack, needle
  if grep -qF -- "$3" <<<"$2"; then echo "ok   $1"; else echo "FAIL $1"; return 1; fi
}

check expect_in "proxy saw the target with credentials" "$proxy_log" "GET http://smoke-target.test/ auth=ok"
check expect_in "proxy saw 127.0.0.1 probe" "$proxy_log" "http://127.0.0.1:8999/a"
check expect_in "proxy saw localhost probe" "$proxy_log" "http://localhost:8999/b"
check expect_in "proxy saw control-port probe" "$proxy_log" "$CTRL/canary"
if [ -z "$direct_log" ]; then echo "ok   loopback server: 0 direct hits"; else echo "FAIL direct hits:"; echo "$direct_log"; fail=1; fi
if grep -qF -- "$SECRET" <<<"$sidecar_log"; then echo "FAIL proxy secret found in sidecar logs"; fail=1; else echo "ok   no proxy secret in sidecar logs"; fi
if grep -qF "/canary" <<<"$sidecar_log"; then echo "FAIL control port was reached by the page"; fail=1; else echo "ok   sidecar app never saw the control-port probe"; fi

[ "$fail" = 0 ] && echo "smoke passed" || { echo "--- proxy log"; echo "$proxy_log"; echo "--- sidecar log"; echo "$sidecar_log" | tail -30; exit 1; }
