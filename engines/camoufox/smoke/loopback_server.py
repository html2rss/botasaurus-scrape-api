"""Loopback canary inside the sidecar container: any hit is a direct (unproxied) request."""

import http.server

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


open(LOG, "w").close()
http.server.ThreadingHTTPServer(("127.0.0.1", 8999), Handler).serve_forever()
