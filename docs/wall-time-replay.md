# Wall-time replay

Production traffic is too sparse to compare optimizations, so every wall-time PR cites a before/after
from this local replay.

```sh
make replay REPLAY_SUMMARY=/tmp/before.json     # builds the image, then replays
python3 scripts/bench_scrape.py --replay --image botasaurus-api --rounds 3 --summary /tmp/after.json
python3 scripts/bench_scrape.py --header-probe --url https://www.who.int/news   # rejected-header check
```

- URL set: `scripts/replay_urls.txt` (one listing URL per top production host), `execution_mode=auto`,
  `caller=replay`, sequential requests, `--rounds` passes (default 3).
- Two variants, each on a fresh container: `cold` (`SCRAPE_PREWARM=false`) and `warm`
  (`SCRAPE_PREWARM=true`; the pool fills after the first browser scrape, so `warm_hit` counts show how
  much of the run was warm). Nothing is discarded; round 1 of `cold` is the cold-start cost.
- Numbers come from the container's `scrape_finished` JSON logs: p50/p95 of `duration_ms` and each phase
  over the events that logged the phase (`n_present` says how many; `-` means none), per host and overall, plus outcome, tier and `warm_hit` counts.
  Per-host p95 prints `-` below n=20; compare overall and p50 first. A warning prints when logged events are fewer than requests.
- Local egress differs from production, so challenge outcomes and absolute times will not match
  production. Compare before and after on the same machine, back to back, and rerun when the two differ
  by less than the run-to-run spread.
