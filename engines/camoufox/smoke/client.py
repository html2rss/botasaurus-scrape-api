"""Runs inside the sidecar container against its own control port."""

import json
import sys
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8080"


def post(body: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        BASE + "/v1/render",
        json.dumps(body).encode(),
        {"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


proxy, ctrl, secret = sys.argv[1], sys.argv[2], sys.argv[3]
dead_proxy = proxy.rsplit(":", 1)[0] + ":9"

status, body = post(
    {"url": "http://smoke-target.test/", "context": {"proxy_url": proxy}}
)
assert status == 200 and body["error"] is None, (status, body.get("error"))
assert "proxied-by-smoke" in body["html"], body["html"][:200]
print("render via proxy ok", body["phase_ms"])

# The identity is pinned to Windows, and the pruned image still renders.
status, body = post({"url": "http://ua.test/", "context": {"proxy_url": proxy}})
assert status == 200 and body["error"] is None, (status, body.get("error"))
assert "ua:" in body["html"] and "Windows" in body["html"], body["html"]
print("identity is Windows:", body["html"][-90:])

# Cross-render isolation: render 2 must not see render 1's cookie or localStorage.
for n in (1, 2):
    status, body = post({"url": "http://iso.test/", "context": {"proxy_url": proxy}})
    assert status == 200 and body["error"] is None, (status, body.get("error"))
    assert "seen:|null" in body["html"], (n, body["html"])
print("cross-render isolation ok")

# Proxy down: the render fails and nothing falls back to a direct connection.
for target in (
    "http://127.0.0.1:8999/dead",
    "http://[::1]:8999/dead",
    "http://smoke-target.test/",
):
    status, body = post(
        {"url": target, "step_budget_s": 15, "context": {"proxy_url": dead_proxy}}
    )
    assert body["error"] is not None and body["html"] == "", (target, status, body)
    assert secret not in json.dumps(body), body
print("proxy down: renders fail, no direct fallback")

status, body = post(
    {
        "url": f"http://loopback.test/?ctrl={ctrl}",
        "wait": {"selector": "body[data-done]", "timeout_s": 20},
        "context": {"proxy_url": proxy},
    }
)
assert status == 200 and body["error"] is None, (status, body.get("error"))
print("loopback probe page ok")

status, body = post(
    {"url": "ftp://smoke-target.test/", "context": {"proxy_url": proxy}}
)
assert (
    status == 422 and secret not in json.dumps(body) and "input" not in json.dumps(body)
), (status, body)
status, _ = post({"url": "http://smoke-target.test/", "context": {}})
assert status == 422, status
status, _ = post({"url": "http://smoke-target.test/"})
assert status == 422, status
print("render without proxy_url refused (422)")
