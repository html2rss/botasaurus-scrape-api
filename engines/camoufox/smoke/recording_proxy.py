"""Recording HTTP proxy for the sidecar smoke.

Logs every request line to stdout. Plain-http absolute-URI requests get a tiny page;
requests aimed at loopback or at the sidecar control port are logged and refused
(403), never forwarded. CONNECT is refused, except to the hosts in TUNNEL_ALLOW
(opt-in, for the Turnstile smoke), which are tunnelled and logged.
"""

import asyncio
import base64
import os
from urllib.parse import urlsplit

PORT = int(os.environ.get("PORT", "8001"))
CONTROL = os.environ.get("CONTROL_HOSTPORT", "")  # "<sidecar-ip>:8080"
TUNNEL_ALLOW = {h for h in os.environ.get("TUNNEL_ALLOW", "").split(",") if h}
EXPECTED_AUTH = (
    "Basic " + base64.b64encode(os.environ["PROXY_CREDENTIAL"].encode()).decode()
)  # "user:secret"

UA_PAGE = b"""<html><body><script>document.body.textContent = "ua:" + navigator.userAgent;</script></body></html>"""

ISOLATION_PAGE = b"""<html><body><script>
const before = document.cookie + "|" + localStorage.getItem("iso");
document.cookie = "iso=value-from-render; path=/";
localStorage.setItem("iso", "value-from-render");
document.body.textContent = "seen:" + before;
</script></body></html>"""

# The sitekey rides in the query string; the widget callback publishes a token prefix.
TURNSTILE_PAGE = b"""<html><body><h1>turnstile-fixture</h1>
<div id=w></div>
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit" async></script>
<script>
window.onload = () => turnstile.render("#w", {
  sitekey: new URLSearchParams(location.search).get("sitekey"),
  callback: t => { document.body.dataset.solved = t.slice(0, 8); },
});
</script></body></html>"""

PAGE = b"""<html><body><h1 id=t>proxied-by-smoke</h1><script>
const q = new URLSearchParams(location.search);
const urls = ["http://127.0.0.1:8999/a", "http://localhost:8999/b", "http://[::1]:8999/c"];
if (q.get("ctrl")) urls.push(q.get("ctrl") + "/canary");
Promise.allSettled(urls.map(u => fetch(u, {mode: "no-cors"}))).then(() => {
  document.body.dataset.done = "1";
});
</script></body></html>"""


def refused(target: str) -> bool:
    parts = urlsplit(target)
    host = (parts.hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1") or parts.netloc == CONTROL


def header(head: bytes, name: str) -> str:
    prefix = name.lower() + ":"
    for line in head.split(b"\r\n")[1:]:
        text = line.decode(errors="replace")
        if text.lower().startswith(prefix):
            return text.split(":", 1)[1].strip()
    return ""


async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
    try:
        while chunk := await src.read(65536):
            dst.write(chunk)
            await dst.drain()
    except OSError:
        pass
    finally:
        dst.close()


async def tunnel(
    target: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    host, port = target.rsplit(":", 1)
    upstream, remote = await asyncio.open_connection(host, int(port))
    writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
    await writer.drain()
    await asyncio.gather(pipe(reader, remote), pipe(upstream, writer))


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        head = await reader.readuntil(b"\r\n\r\n")
        method, target, *_ = head.split(b"\r\n")[0].decode().split()
        authed = header(head, "Proxy-Authorization") == EXPECTED_AUTH
        print(f"{method} {target} auth={'ok' if authed else 'none'}", flush=True)
        if not authed:
            writer.write(
                b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                b'Proxy-Authenticate: Basic realm="smoke"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n'
            )
        elif method == "CONNECT" and target.rsplit(":", 1)[0] in TUNNEL_ALLOW:
            await tunnel(target, reader, writer)
            return
        elif method == "CONNECT":
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
        elif refused(target):
            writer.write(
                b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
        else:
            page = {
                "iso.test": ISOLATION_PAGE,
                "ua.test": UA_PAGE,
                "turnstile.test": TURNSTILE_PAGE,
            }.get(
                urlsplit(target).hostname or "", PAGE
            )
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s"
                % (len(page), page)
            )
        await writer.drain()
    finally:
        writer.close()


async def main() -> None:
    server = await asyncio.start_server(handle, "0.0.0.0", PORT)
    async with server:
        await server.serve_forever()


asyncio.run(main())
