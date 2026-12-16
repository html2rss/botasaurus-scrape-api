#!/usr/bin/env bash
# End to end: deploy/compose.camoucat.yml built from this tree. Not wired into CI.
set -euo pipefail

cd "$(dirname "$0")/.."
COMPOSE=(docker compose -p camoucat-e2e -f deploy/compose.camoucat.yml)
BASE_URL="http://127.0.0.1:4010"
cleanup() { "${COMPOSE[@]}" down -v --remove-orphans >/dev/null 2>&1 || true; }
trap cleanup EXIT
fail() { echo "[e2e] FAIL: $*" >&2; exit 1; }

"${COMPOSE[@]}" up -d --build --wait --wait-timeout 300
for _ in $(seq 1 30); do curl -fsS "$BASE_URL/health" >/dev/null 2>&1 && break; sleep 1; done

scrape() {
  curl -sS -H 'Content-Type: application/json' -w '\n%{http_code}' \
    -d "{\"url\":\"$1\",\"execution_mode\":\"browser\"}" "$BASE_URL/scrape"
}

echo "[e2e] (a) public target"
out="$(scrape https://example.com)"; code="${out##*$'\n'}"
[[ "$code" == 200 && "$out" == *"Example Domain"* ]] || fail "(a) status=$code ${out:0:400}"
finished="$("${COMPOSE[@]}" logs api --no-log-prefix | grep ' scrape_finished ' | tail -1)"
[[ "$finished" == *" engine=camoucat "* ]] || fail "(a) scrape_finished lacks engine=camoucat: $finished"
navigate_ms="$(sed -n 's/.* navigate_ms=\([0-9]*\).*/\1/p' <<<"$finished")"
[[ "${navigate_ms:-0}" -gt 0 ]] || fail "(a) navigate_ms=${navigate_ms:-missing}"
echo "[e2e] engine=camoucat navigate_ms=$navigate_ms"

echo "[e2e] (b) private targets"
for target in http://169.254.169.254/ "http://127.0.0.1:4010/health"; do
  out="$(scrape "$target")"; code="${out##*$'\n'}"
  [[ "$code" == 200 ]] && fail "(b) $target was served"
  [[ "$out" == *'"error"'* ]] || fail "(b) $target: no error body"
  echo "[e2e] $target -> HTTP $code blocked"
done

echo "[e2e] (c) listener secret in logs"
# The credential is random per request and lives only in memory, so match its shape.
hits="$("${COMPOSE[@]}" logs --no-log-prefix 2>&1 | grep -cE 'egress:[A-Za-z0-9_-]{20,}@' || true)"
[[ "$hits" == 0 ]] || fail "(c) $hits log lines carry a proxy credential"
echo "[e2e] 0 hits"

echo "[e2e] (d) sidecar publishes no port"
cid="$("${COMPOSE[@]}" ps -q camoucat)"
published="$(docker inspect -f '{{range $port, $bindings := .NetworkSettings.Ports}}{{if $bindings}}{{$port}} {{end}}{{end}}' "$cid")"
[[ -z "${published// /}" ]] || fail "(d) camoucat publishes: $published"
echo "[e2e] none"
echo "[e2e] PASS"
