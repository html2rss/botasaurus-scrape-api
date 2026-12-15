"""Loopback canary inside the sidecar container: any hit is a direct (unproxied) request.

Listens on 127.0.0.1 and ::1 (when the container has IPv6 loopback) and writes READY
once every listener is bound.
"""

import http.server
import socket
import threading

LOG = "/tmp/direct-hits.log"


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        with open(LOG, "a") as f:
            f.write(f"DIRECT-HIT {self.path}\n")
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(b"direct")

    def log_message(self, *args: object) -> None:
        pass


class V6Server(http.server.ThreadingHTTPServer):
    address_family = socket.AF_INET6


open(LOG, "w").close()
servers: list[http.server.HTTPServer] = [
    http.server.ThreadingHTTPServer(("127.0.0.1", 8999), Handler)
]
try:
    servers.append(V6Server(("::1", 8999), Handler))
except OSError as exc:
    print(f"no ::1 listener: {exc}", flush=True)
for server in servers:
    threading.Thread(target=server.serve_forever, daemon=True).start()
with open("/tmp/canary-ready", "w") as f:
    f.write(",".join(str(s.server_address[0]) for s in servers))
threading.Event().wait()
