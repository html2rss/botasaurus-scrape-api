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


proxy, ctrl = sys.argv[1], sys.argv[2]

status, body = post(
    {"url": "http://smoke-target.test/", "context": {"proxy_url": proxy}}
)
assert status == 200 and body["error"] is None, (status, body.get("error"))
assert "proxied-by-smoke" in body["html"], body["html"][:200]
print("render via proxy ok", body["phase_ms"])

status, body = post(
    {
        "url": f"http://loopback.test/?ctrl={ctrl}",
        "wait": {"selector": "body[data-done]", "timeout_s": 20},
        "context": {"proxy_url": proxy},
    }
)
assert status == 200 and body["error"] is None, (status, body.get("error"))
print("loopback probe page ok")

status, _ = post({"url": "http://smoke-target.test/", "context": {}})
assert status == 422, status
status, _ = post({"url": "http://smoke-target.test/"})
assert status == 422, status
print("render without proxy_url refused (422)")
