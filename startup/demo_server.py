"""A real, disposable HTTP listener for the port-conflict demonstration."""
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from startup import HOST


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/api/info":
            self.send_error(404)
            return
        body = b'{"service":"orders-api"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-TraceLoop-Instance", os.environ["TRACELOOP_INSTANCE"])
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    # Never share a port with a listener that won the race after our preflight.
    ThreadingHTTPServer.allow_reuse_address = False
    with ThreadingHTTPServer((HOST, int(sys.argv[1])), Handler) as server:
        server.serve_forever()
