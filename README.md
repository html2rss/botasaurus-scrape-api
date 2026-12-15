# Botasaurus Docker API

Docker-only FastAPI service that uses [Botasaurus](https://github.com/omkarcloud/botasaurus) to fetch rendered HTML and best-effort response metadata.

## What This Is

- Containerized API surface:
  - `GET /health`
  - `POST /scrape`
- Intended usage: run and test through Docker only.
- Runtime boundary: async FastAPI handler delegates sync browser work to a bounded threadpool (`SCRAPE_MAX_WORKERS`, default `4`), with per-request total and post-boot work timeouts (`SCRAPE_TIMEOUT_SECONDS`, default `45`; `SCRAPE_WORK_TIMEOUT_SECONDS`, default `30`).
- On-demand isolation-first runtime: every scrape request runs with an ephemeral browser profile and request-scoped runtime dir, then gets fully cleaned up.
- Optional Sentry ops telemetry when `SENTRY_DSN` is set (see [Sentry](#sentry-optional)).

## Prerequisites

- Docker
- `curl`
- `python3` (used by smoke assertions)

## Quick Start (Docker Only)

The supported run is a hardened container: read-only root filesystem, all
capabilities dropped, no-new-privileges, and writable tmpfs mounts for `/tmp`
and `$HOME` (uid/gid of `appuser`). Chromium crashpad needs a writable HOME;
request profiles live under `/tmp/scrape` on the `/tmp` tmpfs.

```bash
docker run --rm -p 4010:4010 \
  --init --shm-size=1gb \
  --read-only --cap-drop ALL --security-opt no-new-privileges:true \
  --tmpfs /tmp:size=512m \
  --tmpfs /home/appuser:size=128m,uid=1000,gid=1000,mode=700 \
  --memory 2g \
  html2rss/botasaurus-scrape-api:latest
```

Or run from this repository directory (`make serve` uses the same hardening):

```bash
make serve
```

Health check:

```bash
make health
```

Example scrape:

```bash
make scrape-example
```

## Docker Compose

Use a dedicated Sentry project — map `BOTASAURUS_SENTRY_DSN` to `SENTRY_DSN`; do not reuse the html2rss-web DSN.

```yaml
services:
  botasaurus:
    image: html2rss/botasaurus-scrape-api:latest
    restart: unless-stopped
    ports:
      - "127.0.0.1:4010:4010"
    environment:
      SENTRY_DSN: ${BOTASAURUS_SENTRY_DSN:-}
      SENTRY_ENVIRONMENT: ${ENVIRONMENT:-production}
      SENTRY_RELEASE: ${GIT_SHA:-unknown}
```

## Published Image

Docker Hub image:

`html2rss/botasaurus-scrape-api`

Pull latest:

```bash
docker pull html2rss/botasaurus-scrape-api:latest
```

Pull immutable commit tag:

```bash
docker pull html2rss/botasaurus-scrape-api:<git-sha>
```

Publish policy:

- GitHub Actions publishes from `main` branch pushes.
- Published tags are `latest` and the full commit SHA.

## Smoke Test

Run end-to-end smoke checks (build, boot, health, scrape happy path, localhost guardrail, diagnostics, isolation). Smoke containers use the same production hardening flags as the supported `docker run` above and assert no `/tmp/bota` leftover after browser scrapes.

```bash
make smoke
```

Expected result: script prints `[smoke] PASS` and exits `0`.

## API Contract

Machine-readable contract: [`openapi.yaml`](openapi.yaml), generated from the FastAPI app with `make openapi`. Do not hand-edit it. `make check` runs `make openapi-verify` and fails if the snapshot does not match a fresh `app.openapi()` dump.

A running container also serves FastAPI's live schema and UIs at `/openapi.json`, `/docs`, and `/redoc`. Those are framework defaults, not additional scrape endpoints.

Human examples follow. OpenAPI 2.0.0 is a breaking wire cut from 1.x:

- `scroll_to_bottom` → `scroll` (scroll means scroll-to-bottom / lazy-load)
- `window_size: [w, h]` → `{ "width": w, "height": h }`
- `blocked_detected` / `challenge_detected` / `detected_challenge` → `diagnostics.challenge.{blocked,detected,marker}`
- `request_id`, `attempts`, `strategy_used`, `render_ms`, `execution_tier`, optional `timeout_phase` → `diagnostics.*`
- error bodies no longer include `html`; 400/422 `error_category` is `validation`
- schema names `ScrapeResponse` → `ScrapeSuccess` + `ScrapeError`

### `GET /health`

Returns service status and detected Botasaurus version.

Example shape:

```json
{
  "status": "ok",
  "service": "botasaurus-scrape-api",
  "botasaurus_version": "4.x.x"
}
```

### `POST /scrape`

Optional transport header `X-Request-Id`: when present and path-safe, the same value is echoed in `diagnostics.request_id` on every response envelope (success and error).

Request body (minimum):

```json
{
  "url": "https://example.com"
}
```

Request body (full options):

```json
{
  "url": "https://example.com",
  "execution_mode": "auto",
  "navigation_mode": "auto",
  "max_retries": 2,
  "wait_for_selector": "h1",
  "wait_timeout_seconds": 15,
  "scroll": true,
  "block_images": true,
  "block_images_and_css": false,
  "block_trackers": true,
  "wait_for_complete_page_load": true,
  "user_agent": "Mozilla/5.0 ...",
  "headers": {
    "Accept-Language": "en-US,en;q=0.9",
    "Cookie": "session=..."
  },
  "cookies": {
    "session": "..."
  },
  "window_size": {"width": 1920, "height": 1080},
  "lang": "en-US",
  "headless": false,
  "proxy": "http://user:pass@proxy:port"
}
```

Request options (contract):

- `execution_mode`:
  - `auto` (default): attempts fast anti-detect HTTP request (`curl_cffi` / TLS fingerprinting) first; escalates to real browser driver if challenge or dynamic hydration is required.
  - `request`: anti-detect HTTP request tier only (fastest, low memory).
  - `browser`: full headless/stealth Chromium browser tier.
- `navigation_mode`:
  - `auto` (default): `google_get` -> `google_get(bypass_cloudflare=true)` -> `get`
  - `get`: only `get`
  - `google_get`: only `google_get`
  - `google_get_bypass`: only `google_get(bypass_cloudflare=true)`
- `max_retries`: `0..3`, default `2` (attempts = `1 + max_retries`, with `auto` capped by 3 strategy steps).
- `wait_for_selector`: if set, response waits for selector before capture (routes to browser tier).
- `wait_timeout_seconds`: selector wait timeout (default `15`). Values outside `[1, SCRAPE_WORK_TIMEOUT_SECONDS]` (default `30`) are clamped into that range so scrape still runs.
- `scroll`: if true, scrolls to the bottom to trigger lazy-loaded feeds (routes to browser tier).
- `block_images`: pass image blocking to driver. Default `true`.
- `block_images_and_css`: pass image+css blocking to driver. Default `false`.
- `block_trackers`: block tracking/ad networks and web fonts to speed up rendering. Default `true`.
- `wait_for_complete_page_load`: pass page-load wait behavior to driver. Default `true`.
- `user_agent`: explicit user agent string passed to driver.
- `headers`: custom HTTP request headers sent only to the origin (scheme, host, port) of `url`. The request client follows redirects hop by hop and drops them on any hop to another origin. The browser adds them only to same-origin requests, so subresources and third-party scripts from other origins, and redirect hops to other origins, never receive them. An `http`→`https` or apex→`www` redirect counts as a different origin. The browser drops transport headers Chromium refuses to override (`Host`, `Content-Length`, `Transfer-Encoding`, `Proxy-*`, …) and logs `scoped_headers_dropped`. A `User-Agent` header still sets the user agent for every request.
- `cookies`: key-value cookies map sent only to the host of `url` (including through redirects back to it); cookies the site sets along a redirect chain follow their own domain scope.
- `window_size`: viewport object `{ "width": 1920, "height": 1080 }` passed to driver.
- `lang`: browser language passed to driver (for example `en-US`).
- `timezone`: IANA timezone the browser reports to pages (`Intl`, `Date`, workers), for example `Europe/Berlin`. Set it to the upstream proxy's exit location. It defaults to `SCRAPE_DEFAULT_TIMEZONE`, else UTC. Browser tier only; unknown ids return `422`.
- `headless`: pass headless browser mode to driver. Default `false`. Both modes render WebGL through SwiftShader (`--use-angle=swiftshader`), so pages see the same software renderer either way. The headed virtual display has no GL of its own.
- `proxy`: upstream `http://` proxy URL (credentials allowed) for the browser and request tiers, chained behind the service's egress guard. Invalid or blocked proxy URLs are rejected by SSRF guardrails.

Success response (`ScrapeSuccess`, HTTP 200):

```json
{
  "url": "https://example.com",
  "final_url": "https://example.com/",
  "status_code": 200,
  "headers": {
    "content-type": "text/html; charset=utf-8"
  },
  "html": "<!doctype html>...",
  "metadata_error": null,
  "xhr_responses": [],
  "diagnostics": {
    "request_id": "b01ef2f8-f641-4e75-8ef2-0b73f7b4f372",
    "attempts": 1,
    "strategy_used": null,
    "render_ms": 154,
    "execution_tier": "http_request",
    "challenge": {
      "blocked": false,
      "detected": false,
      "marker": null
    }
  }
}
```

Error response (`ScrapeError`, HTTP 400/403/422/502/504). No `html`:

```json
{
  "url": "https://example.com",
  "error": "Target URL is blocked",
  "error_category": "validation",
  "diagnostics": {
    "request_id": "b01ef2f8-f641-4e75-8ef2-0b73f7b4f372",
    "attempts": 0,
    "strategy_used": null,
    "render_ms": 0,
    "execution_tier": null,
    "challenge": null
  }
}
```

Field behavior:

- `html`: rendered page HTML, UTF-8-normalized. Present on success only.
- `headers`, `status_code`, `final_url`: best-effort metadata and may be `null`. When `html` is present, document `headers` `content-type` is `text/html; charset=utf-8`.
- `error`: failure message on `ScrapeError`.
- `metadata_error`: populated when metadata extraction fails but HTML scrape succeeds.
- `cookies`: always-on additive name/value map of cookies set for the target host during the scrape (e.g. an anti-bot clearance cookie). Send it back in the `cookies` request field to reuse the session; the service itself stays stateless. Success responses only.
- `diagnostics.request_id`: unique per request for tracing.
- `diagnostics.attempts`: actual attempts performed.
- `diagnostics.strategy_used`: browser navigation strategy on the final attempt, or `null` on the HTTP-request tier.
- `diagnostics.render_ms`: elapsed render/runtime milliseconds.
- `diagnostics.execution_tier`: `http_request` or `browser_driver`.
- `diagnostics.challenge`: anti-bot assessment (`blocked`, `detected`, `marker`), or `null` when detection did not run.
- `diagnostics.timeout_phase`: on `error_category=timeout` only — which stage burned the budget: `queue` (threadpool wait), `boot` (browser/driver start), or `work` (navigate/wait/scroll). `null` on non-timeout outcomes.
- `xhr_responses`: always-on additive list of JSON XHR/fetch sub-resource bodies captured during the browser tier (empty for HTTP-request tier). Each entry is `{url, status_code, headers, body}`. `headers` keep only `content-type` (Set-Cookie and other headers are dropped). Caps: at most 20 responses, 500 KB per body, 2 MB aggregate across bodies. Main document responses are excluded. Collector state is reset between strategy retries so challenge interstitials do not pollute a later successful attempt. Candidate filtering for article-likeness is a client concern.
- `error_category`:
  - `timeout` — outer handler budget, queue wait, or a tier exception whose message contains `timeout` (browser and request tiers). Those tier timeouts also set `diagnostics.timeout_phase` (`boot`/`work`; request-tier timeouts are `work`).
  - `challenge_block`
  - `navigation_error`
  - `metadata_error`
  - `validation` (400 URL rejection and 422 schema failures)

Status codes:

- `200`: scrape completed (`ScrapeSuccess`).
- `400`: URL rejected by validation (for example unresolved host). `error_category` is `validation`.
- `403`: URL blocked by SSRF guardrails.
- `422`: request schema validation failed. Body is the scrape error envelope (`url`, `error`, `error_category`, `diagnostics`), not FastAPI `{"detail":[...]}`. `error_category` is `validation`.
- `502`: scrape execution failure/challenge block.
- `504`: scrape timed out.

### Timeout / challenge triage

| Signal | Ops meaning |
| :--- | :--- |
| `timeout_phase=queue` | Capacity/workers — threadpool wait burned the budget |
| `timeout_phase=boot` | RAM/shm/prewarm canary — browser/driver failed to start in time |
| `timeout_phase=work` | Slow or hostile target — navigate/wait/scroll exceeded budget |
| `challenge_block` | Product signal — anti-bot surface (502), not a timeout |

On outer **504**, queued Futures are cancelled (work never starts). In-flight scrapes stop at the next deadline check or step timeout.

## Runtime Flow And Invariants

`POST /scrape` executes this path:

1. Validate URL and SSRF guardrails.
2. Run scrape work in threadpool (`loop.run_in_executor`).
3. Build request-scoped runtime dir and profile under `/tmp/scrape/<request_id>`.
4. Create `Driver(...)` with request options.
5. Run strategy loop (`auto` or explicit mode) and optional selector wait.
6. Return HTML plus main-document status/headers captured via CDP (browser tier).
7. Always run cleanup in `finally`:
   - close driver
   - delete runtime dir
   - remove request id from in-memory active set

Enforced invariants:

- No cache/profile/driver reuse across requests.
- Request id collision guard is enforced in memory before scrape starts.
- Metadata fetch failure does not discard successful HTML capture (`metadata_error` is set instead).

## URL Safety

The service accepts only `http` and `https` input URLs and blocks sensitive destinations before scrape execution.

Blocked targets include:

- `localhost` and `*.localhost`
- loopback addresses
- private network ranges, including CGNAT shared space `100.64.0.0/10`
- link-local addresses
- multicast, reserved, and unspecified addresses

Exception:

- IPv6 NAT64 well-known prefix `64:ff9b::/96` is allowed when the embedded IPv4 address is public. IPv4-mapped IPv6 (`::ffff:a.b.c.d`) is judged by its IPv4 address.

The same policy also runs inside the browser and the request tier, not only on the input URL. Each Chromium driver (warm spares included) and each request-tier call sends all traffic through its own loopback egress proxy. That covers navigations, redirects, sub-resources, XHR/fetch, iframes and websockets. The proxy resolves each destination once, refuses blocked addresses, and connects to the exact IP it checked, so DNS rebinding cannot switch a host to a private address after the check. Chromium runs with `--proxy-bypass-list=<-loopback>` and `--disable-quic`. Each profile is seeded with the WebRTC preference `disable_non_proxied_udp`, because the matching command-line flag is ignored by the bundled Chromium. WebRTC then gathers no candidates, so it can neither send UDP to a page-chosen STUN address nor reveal the host IP. No traffic skips the proxy.

- A refused sub-request is dropped and logged as `egress_blocked` (`dest_host`, `dest_port`, `reason`, plus the scrape's `request_id` and `host`). Each host is logged once per navigation attempt, and repeats are only counted. The page still succeeds.
- When anything was refused or failed, each egress proxy logs one `egress_summary` as it closes. The fields are `lookups`, `blocked_connections`, `blocked_unrecorded` (hosts beyond the 1024-host ledger), `dns_timeouts`, `dns_failures`, `connect_failures`, `upstream_refused`, `upstream_status` (for example `407` or `402` from a residential gateway), `upstream_configured`, `request_id` and `host`. The level is `WARNING` when the upstream refused a tunnel or DNS timed out, and `INFO` otherwise.
- A refused main-frame navigation or redirect returns `403` with `error_category: validation`, the same as the pre-check. Only hosts in the page's own navigation chain count. In the browser that is the target plus its redirect hops, taken from CDP. The request tier only follows the redirect chain, so any refusal there counts. Blocks count per navigation attempt, so a sub-request refused on an earlier retry cannot turn a later failure into a 403.
- A request `proxy` becomes the egress proxy's upstream. The proxy host is resolved and pinned the same way, and its credentials are sent as `Proxy-Authorization`. Each destination is still resolved and checked locally first, so a blocked host is refused and a host the service cannot resolve fails even if the upstream could resolve it. After the check, the upstream receives the hostname (`CONNECT host:port`, or an absolute-form URL with the original authority) and resolves it on its own network. Our private network is not reachable from there. TLS-inspecting upstreams need the name (they also need their CA trusted, which this service does not do), and geo-routed CDNs then pick the edge nearest the exit node. Only `http://` upstream proxies are supported.
- Each egress proxy resolves a host once per scrape and reuses that checked answer for the page's later connections. It holds at most 4 lookups on the shared DNS pool at once, counted until the lookup thread returns. A page that floods slow DNS names therefore stalls only its own scrape.

Host-level egress filtering of the container network is out of scope.

## Isolation Guarantee

- Each `/scrape` request gets its own runtime directory: `/tmp/scrape/<request_id>`.
- Browser profile/session artifacts are request-scoped only.
- No cache/profile/driver reuse across requests.
- Cleanup is enforced in `finally`: driver close + runtime directory delete + request-id in-memory state scrub.
- Before each scrape, orphaned runtime dirs (not tied to an active request id) are pruned; ENOSPC triggers an extra prune-and-retry. Mount `/tmp/scrape` on tmpfs in production (see html2rss-web `docker-compose.yml`).

## Environment Variables

### Sentry (optional)

Use a **separate Sentry project** from html2rss-web (`BOTASAURUS_SENTRY_DSN` → `SENTRY_DSN`). Disabled when `SENTRY_DSN` is unset.

| Variable | Default | Description |
| :--- | :--- | :--- |
| `SENTRY_DSN` | _(unset)_ | Project DSN (`Settings.sentry.dsn`). |
| `SENTRY_ENVIRONMENT` | `production` | Deployment tag (`Settings.sentry.environment`; `ENVIRONMENT` fallback). |
| `SENTRY_RELEASE` | image git SHA | Release tag on events (`Settings.sentry.release`). Published images bake the commit SHA via `GIT_SHA` build-arg; override at runtime if needed. |
| `SENTRY_SEND_DEFAULT_PII` | `false` | Send default PII when `true` (`Settings.sentry.send_default_pii`). |

**Latency attribution:** `scrape_finished` logs flat integer `queue_ms`, `http_tier_ms`, `boot_ms`, `navigate_ms`, `wait_ms`, `bypass_ms`, `harvest_ms` (omitted when the phase did not run; unattributed time stays in `duration_ms`), plus `strategy_used` and the optional request `caller` label (any string accepted; sanitized to `[a-z0-9_.:/-]` and cut to 64 chars at log time; logging only).

**Signal routing:** Sentry is error tracking only (no metrics, tracing or profiling). Only *service-side* failures become grouped Issues: `queue`/`boot` timeouts and failures before any navigation attempt (browser boot, storage). Target-site outcomes (`challenge_block`, `work` timeouts, navigation errors on the page) are product signals: query them from the structured `scrape_finished` log event in your log pipeline.

| Variable | Default | Description |
| :--- | :--- | :--- |
| `LOG_FORMAT` | `text` | Log line format. `text` keeps `event k=v` messages (smoke greps). `json` emits one JSON object per line with `ts`, `level`, `logger`, `event_name`, `msg`, and typed fields for collectors. Each admitted scrape emits one terminal `scrape_finished` event (`request_id`, host, modes, tier, status, error_category, timeout_phase, attempts, warm_hit, cookies_sent, proxy_configured, marker, vendor, signal, render_ms, duration_ms). `vendor` (`datadome`, `cloudflare`, `vercel`, `unknown`) and `signal` (`html`, `header`, `status`, `driver`, `surface`) are set on `challenge_block` only. `request_tier_escalating` and `scrape_challenge_detected` carry the same `marker`/`vendor`/`signal` fields. |
| `SCRAPE_MAX_WORKERS` | `4` | Threadpool worker limit for sync browser execution. On low-RAM hosts (for example Docker with `--memory=768m` or a 1–2 vCPU VM), use `1` or `2` to limit concurrent Chromium boots; higher values increase queue wait and swap pressure without improving wall time. |
| `SCRAPE_TIMEOUT_SECONDS` | `45` | Handler wall-clock budget in seconds (queue, browser boot, and work). |
| `SCRAPE_WORK_TIMEOUT_SECONDS` | `30` | Post-boot navigate, selector wait, and scroll budget in seconds. |
| `SCRAPE_RUNTIME_MIN_FREE_BYTES` | `268435456` (256 MiB) | Prune orphan runtime dirs when free space drops below this threshold. |
| `SCRAPE_DEFAULT_TIMEZONE` | unset (UTC) | IANA timezone for browser scrapes that send no `timezone`, for example the region of the host's own IP. Invalid ids fail at startup. |
| `SCRAPE_PREWARM` | `false` | Opt-in single-slot Chromium prewarm. When `true`, fingerprint-matching browser scrapes reuse a spare driver built after the previous scrape. Requires **single uvicorn worker** when enabled; multi-worker deployments do not share spare state and worker restarts delete foreign `spare-*` dirs. Keep off until canary on `--shm-size=1gb` + `init: true` shows stable RSS. |
| `SCRAPE_PREWARM_IDLE_TTL_SECONDS` | `600` | Close an unused warm spare after this many seconds. `0` disables idle reap — one Chromium remains in RAM until process exit. |
| `SCRAPE_PREWARM_MIN_REFILL_SECONDS` | `30` | Minimum interval between spare rebuilds. |
| `SCRAPE_RUNTIME_STATS_INTERVAL_SECONDS` | `60` | Emit a `runtime_stats` heartbeat (cgroup memory, Chromium process count, `/tmp` free bytes, runtime dirs, active requests, warm spare present). `0` disables the heartbeat. Startup always runs `runtime_preflight` (HOME writable, runtime root writable, Chromium binary present). |

## Example Calls


Easy mode:

```bash
curl -s -X POST http://localhost:4010/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com"}'
```

Hard-target mode:

```bash
curl -s -X POST http://localhost:4010/scrape \
  -H 'Content-Type: application/json' \
  -d '{
    "url":"https://truthsocial.com/@realDonaldTrump",
    "navigation_mode":"auto",
    "max_retries":2,
    "wait_timeout_seconds":15,
    "headless":false
  }'
```

Challenge-target mode (recommended):

```bash
curl -s -X POST http://localhost:4010/scrape \
  -H 'Content-Type: application/json' \
  -d '{
    "url":"https://www.wsj.com/",
    "navigation_mode":"auto",
    "max_retries":2,
    "headless":false,
    "proxy":"http://user:pass@residential-proxy:port"
  }'
```

Note: if your IP is already flagged, you may still get challenge pages. In that case use a fresh residential IP.

## Make Targets

- `make` / `make check`: Ruff, Hadolint, Spectral, unit tests, and `make openapi-verify`.
- `make lint`: Ruff plus Hadolint plus Spectral.
- `make spectral`: lint `openapi.yaml` with Spectral in Docker (`stoplight/spectral:6`).
- `make ready`: same as `make check` (pre-PR gate; run `make smoke` when Docker behavior changes).
- `make test`: run host unit tests.
- `make openapi`: regenerate `openapi.yaml` from `app.openapi()`.
- `make openapi-verify`: fail if `openapi.yaml` does not match a fresh dump.
- `make build`: build Docker image.
- `make serve`: build and run API container on `localhost:4010`.
- `make health`: call `GET /health` on running service.
- `make scrape-example`: call `POST /scrape` with `https://example.com`.
- `make smoke`: run end-to-end smoke suite.
