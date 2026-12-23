#!/usr/bin/env python3
"""A tiny delivery agent for trying watchwire: it accepts each wake and prints it.

Usage: WATCHWIRE_RELAY_BEARER=<bearer> python3 examples/wake_receiver.py [PORT]

It serves the one route watchwire calls, POST /api/federation/send, on 127.0.0.1 (port 8792 by
default). A real agent hands `body` to the session named in `to` and answers the same way. Any
answer other than a JSON object without `error` makes watchwire send the wake again.
"""

import hmac
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

PATH = "/api/federation/send"
MAX_BYTES = 262144


class Receiver(BaseHTTPRequestHandler):
    bearer = ""

    def answer(self, code, document):
        data = json.dumps(document).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if self.path != PATH:
            return self.answer(404, {"error": "no such route"})
        given = self.headers.get("Authorization", "")
        if not hmac.compare_digest(given.encode("utf-8"), ("Bearer " + self.bearer).encode("utf-8")):
            return self.answer(401, {"error": "wrong bearer"})
        try:
            size = int(self.headers.get("Content-Length", ""))
            if not 0 < size <= MAX_BYTES:
                raise ValueError("bad size")
            wake = json.loads(self.rfile.read(size))
            to, body = wake["to"], wake["body"]
        except (KeyError, TypeError, ValueError):
            return self.answer(400, {"error": "not a wake"})
        print("--- wake for %s\n%s\n" % (to, body), flush=True)
        self.answer(200, {"status": "written"})

    def log_message(self, *_args):
        pass


def main(argv):
    bearer = os.environ.get("WATCHWIRE_RELAY_BEARER", "").strip()
    if not bearer:
        print("set WATCHWIRE_RELAY_BEARER first", file=sys.stderr)
        return 2
    Receiver.bearer = bearer
    server = HTTPServer(("127.0.0.1", int(argv[0]) if argv else 8792), Receiver)
    print("waiting for wakes on http://127.0.0.1:%d" % server.server_port, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
