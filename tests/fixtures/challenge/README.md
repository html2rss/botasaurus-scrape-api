# Challenge corpus

Shared HTML fixtures for Botasaurus scrape-api `ChallengeDetector` and the html2rss gem `BlockedSurface` module.

**Owner:** `botasaurus-scrape-api/tests/fixtures/challenge/`
**Consumers:** scrape-api unit tests; gem `blocked_surface_spec` loads these files via the sibling path under the org workspace.

Do not duplicate interstitial HTML in gem specs — assert against these files.

## Fixtures

- `cloudflare_interstitial.html`, `datadome_interstitial.html`, `vercel_checkpoint.html`: real interstitials; must be detected.
- `clean.html`, `clean_datadome_tag.html`: ordinary pages; must be clean.
- `clean_cloudflare_passive.html`: ordinary page carrying Cloudflare's passive bot-management scripts (`jsd/main.js` loader, `precursor/main.js` tag); must be clean.

Detection mirrors the gem: each vendor signature needs its `min_matches` distinct markers (Cloudflare and DataDome: 2, Vercel: 1), and Cloudflare's "Just a moment..." counts only inside `<title>`.
