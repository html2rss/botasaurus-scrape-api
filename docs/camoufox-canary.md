# Camoufox canary: flip runbook

`CAMOUFOX_CANARY_PERCENT` (0-100, default `0`) sends that share of browser-tier scrapes to Camoufox first. Selection is a salted `sha256(request_id) % 100` (per-process random salt, so a client-supplied `X-Request-Id` cannot pick the engine). Hosts land in both arms statistically over many refreshes; query 1 keeps only hosts seen in both. A first-arm `challenge_block`, `navigation_error` or crash retries once on Botasaurus when at least 8 s (13 s without a ready warm spare, for a cold boot) remain on the total clock; the caller gets the fallback's result.

`scrape_finished` records the first arm separately, so the comparison is not hidden by the fallback:

| Field | Meaning |
| --- | --- |
| `engine` | First arm (`camoufox` or `botasaurus`) |
| `engine_outcome`, `engine_ms` | First-arm result (`ok`, an error category, or `exception`) and wall time. Emitted on every browser-tier scrape, so the Botasaurus control arm is comparable |
| `fallback_engine`, `fallback_outcome`, `fallback_ms` | Present only when a fallback ran |
| `outcome`, `error_category`, `duration_ms` | Final result of the request |

Flip when, over one day of refresh traffic: Camoufox pass rate is at least Botasaurus + 10 pp, p95 first-arm duration is at most +3 s, and no new error category appears. Then set `SCRAPE_ENGINE=camoufox`; Botasaurus stays the fallback tier.

The queries below target OpenObserve stream `botasaurus`.

```sql
-- 1. Pass rate per engine, hosts seen in both arms only
SELECT engine, count(*) AS n,
  100.0 * sum(CASE WHEN engine_outcome = 'ok' THEN 1 ELSE 0 END) / count(*) AS pass_pct
FROM "botasaurus"
WHERE event_name = 'scrape_finished' AND engine IS NOT NULL
  AND host IN (
    SELECT host FROM "botasaurus"
    WHERE event_name = 'scrape_finished' AND engine IS NOT NULL
    GROUP BY host HAVING count(DISTINCT engine) = 2)
GROUP BY engine

-- 2. p95 first-arm duration (seconds)
SELECT engine, approx_percentile_cont(engine_ms, 0.95) / 1000.0 AS p95_s
FROM "botasaurus"
WHERE event_name = 'scrape_finished' AND engine IS NOT NULL
GROUP BY engine

-- 3. Failed first-arm outcomes per engine; a row with botasaurus_n = 0 is a new category
SELECT engine_outcome,
  sum(CASE WHEN engine = 'camoufox' THEN 1 ELSE 0 END) AS camoufox_n,
  sum(CASE WHEN engine = 'botasaurus' THEN 1 ELSE 0 END) AS botasaurus_n
FROM "botasaurus"
WHERE event_name = 'scrape_finished' AND engine_outcome != 'ok'
GROUP BY engine_outcome
```
