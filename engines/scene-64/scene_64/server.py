"""Render one text scene with only the Python standard library."""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/health":
            return self.send_error(404)
        data = b'{"status":"ok"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if self.path != "/compose":
            return self.send_error(404)
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 65536:
                raise ValueError
            body = json.loads(self.rfile.read(size))
            count, scene = body["tracks"], body["scene"]
            if type(count) is not int or not 1 <= count <= 64 or not isinstance(scene, dict):
                raise ValueError
            title = scene.get("title", "")
            if not isinstance(title, str) or len(title) > 1024:
                raise ValueError
        except (KeyError, TypeError, ValueError, RecursionError):
            return self.send_error(400)
        text = "\n".join(f"{n + 1}. {title}" for n in range(count))
        data = json.dumps({"text": text}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Looma-Warm-For", "15")
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(os.environ["LOOMA_SERVE_PORT"])), Handler).serve_forever()
