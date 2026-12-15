# Camoufox canary: flip runbook

`CAMOUFOX_CANARY_PERCENT` (0-100, default `0`) sends that share of browser-tier scrapes to Camoufox first. Selection is `sha256(request_id) % 100`, so a host appears in both arms across refreshes. A first-arm `challenge_block` or `navigation_error` retries once on Botasaurus when at least 8 s remain on the total clock; the caller gets the fallback's result.

`scrape_finished` records the first arm separately, so the comparison is not hidden by the fallback:

| Field | Meaning |
| --- | --- |
| `engine` | First arm (`camoufox` or `botasaurus`) |
| `engine_outcome`, `engine_error_category`, `engine_ms` | First-arm result and wall time |
| `fallback_engine`, `fallback_outcome`, `fallback_error_category`, `fallback_ms` | Present only when a fallback ran |
| `outcome`, `error_category`, `duration_ms` | Final result of the request |

Flip when, over one day of refresh traffic: Camoufox pass rate is at least Botasaurus + 10 pp, p95 first-arm duration is at most +3 s, and no new error category appears. Then set `SCRAPE_ENGINE=camoufox`; Botasaurus stays the fallback tier.

The queries below target OpenObserve stream `botasaurus`. Their syntax is not yet verified against OpenObserve (subquery in `IN`, `approx_percentile_cont`); check them before relying on the result.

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

-- 3. Error categories per engine; a row with botasaurus_n = 0 is a new category
SELECT engine_error_category,
  sum(CASE WHEN engine = 'camoufox' THEN 1 ELSE 0 END) AS camoufox_n,
  sum(CASE WHEN engine = 'botasaurus' THEN 1 ELSE 0 END) AS botasaurus_n
FROM "botasaurus"
WHERE event_name = 'scrape_finished' AND engine_error_category IS NOT NULL
GROUP BY engine_error_category
```
