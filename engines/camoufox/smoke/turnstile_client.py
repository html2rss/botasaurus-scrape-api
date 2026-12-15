"""Runs inside the sidecar container: renders the Turnstile fixture with a test sitekey."""

import json
import sys
import urllib.request

BASE = "http://127.0.0.1:8080"
KEYS = {
    "always-pass": "1x00000000000000000000AA",
    "force-interactive": "3x00000000000000000000FF",
}

proxy = sys.argv[1]
failed = False
for name, key in KEYS.items():
    body = {
        "url": f"http://turnstile.test/?sitekey={key}",
        "strategy": "google_get_bypass",
        "step_budget_s": 60,
        "context": {"proxy_url": proxy},
    }
    req = urllib.request.Request(
        BASE + "/v1/render",
        json.dumps(body).encode(),
        {"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        out = json.load(r)
    solved = "data-solved=" in out["html"]
    print(
        f"{name}: solved={solved} bypass_supported={out['signals']['bypass_supported']} "
        f"phase_ms={out['phase_ms']} error={out['error']}"
    )
    failed |= out["error"] is not None or not solved
sys.exit(1 if failed else 0)
